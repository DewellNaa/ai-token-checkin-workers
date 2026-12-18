#!/usr/bin/env python3
"""DoubaoWork 客户端请求参数捕获器（轻量级 MITM 代理，不向系统安装根证书）。

原理（参考 smart-open/TraeWorkAssistant）：
  启动本地临时 HTTPS 代理，以 `--proxy-server=http://127.0.0.1:<port> --ignore-certificate-errors`
  拉起 DoubaoWork.exe，自动截获客户端首页发出的 `/alice/ug/campaign/` 请求中的真实
  Cookie（含 sessionid + 设备级 Cookie）、User-Agent 与 query 参数，保存到
  `.doubao_probe_cache.json` 供 extract_doubao_token.py 静默签到复用。

用法：
  python capture_doubao_probe.py --restart-doubao
"""

import argparse
import datetime
import http.client
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
PROBE_FILE = os.path.join(HERE, ".doubao_probe_cache.json")
DOUBAO_EXE = r"D:\DoubaoWork\app\DoubaoWork.exe"

captured_event = threading.Event()


def generate_ca():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "DoubaoProbeLocalCA")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return key, cert


def generate_host_cert(host, ca_key, ca_cert, tmp_dir):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=7))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    cert_path = os.path.join(tmp_dir, f"{host}.crt")
    key_path = os.path.join(tmp_dir, f"{host}.key")
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    return cert_path, key_path


def parse_cookie_header(cookie_str):
    out = {}
    for part in cookie_str.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k:
                out[k] = v
    return out


def recv_http_request(sock):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            return None, None, None
        buf += chunk
    head_raw, rest = buf.split(b"\r\n\r\n", 1)
    lines = head_raw.decode("latin1").split("\r\n")
    req_line = lines[0]
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip()] = v.strip()
    content_len = int(headers.get("Content-Length") or headers.get("content-length") or 0)
    while len(rest) < content_len:
        chunk = sock.recv(65536)
        if not chunk:
            break
        rest += chunk
    return req_line, headers, rest[:content_len]


def handle_client(client_sock, ca_key, ca_cert, tmp_dir, cert_lock, cert_cache):
    try:
        req_line, headers, _ = recv_http_request(client_sock)
        if not req_line:
            return
        parts = req_line.split(" ")
        if len(parts) < 2 or parts[0].upper() != "CONNECT":
            client_sock.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            return
        host_port = parts[1]
        host, port = (host_port.split(":", 1) + ["443"])[:2]
        port = int(port)
        client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")

        if "doubao.com" not in host:
            # Direct TCP tunnel for non-doubao hosts
            upstream = socket.create_connection((host, port), timeout=15)
            def pipe(a, b):
                try:
                    while True:
                        data = a.recv(65536)
                        if not data:
                            break
                        b.sendall(data)
                except Exception:
                    pass
                finally:
                    try: a.close()
                    except Exception: pass
                    try: b.close()
                    except Exception: pass
            threading.Thread(target=pipe, args=(client_sock, upstream), daemon=True).start()
            pipe(upstream, client_sock)
            return

        # MITM for *.doubao.com
        with cert_lock:
            if host not in cert_cache:
                cert_cache[host] = generate_host_cert(host, ca_key, ca_cert, tmp_dir)
            cert_path, key_path = cert_cache[host]

        srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        srv_ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
        tls_client = srv_ctx.wrap_socket(client_sock, server_side=True)

        while True:
            rline, hdrs, body = recv_http_request(tls_client)
            if not rline:
                break
            rparts = rline.split(" ")
            method = rparts[0]
            path = rparts[1] if len(rparts) > 1 else "/"

            if "/alice/ug/campaign/" in path:
                cookie_str = hdrs.get("Cookie") or hdrs.get("cookie") or ""
                cookies = parse_cookie_header(cookie_str)
                if cookies.get("sessionid"):
                    parsed = urllib.parse.urlsplit(path)
                    ua = hdrs.get("User-Agent") or hdrs.get("user-agent") or ""
                    probe = {
                        "captured_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "host": host,
                        "path": parsed.path,
                        "queryString": parsed.query,
                        "ua": ua,
                        "cookies": cookies,
                        "sessionid": cookies.get("sessionid", ""),
                        "x_tt_passport_csrf_token": hdrs.get("x-tt-passport-csrf-token") or hdrs.get("X-Tt-Passport-Csrf-Token") or "",
                    }
                    with open(PROBE_FILE, "w", encoding="utf-8") as f:
                        json.dump(probe, f, ensure_ascii=False, indent=2)
                    print(f"[CAPTURED] {parsed.path} (cookies={len(cookies)}, ua_len={len(ua)})")
                    captured_event.set()

            # Forward to real upstream
            fwd_hdrs = {k: v for k, v in hdrs.items() if k.lower() not in ("proxy-connection", "connection", "content-length", "accept-encoding")}
            conn = http.client.HTTPSConnection(host, port, timeout=15)
            conn.request(method, path, body=body if body else None, headers=fwd_hdrs)
            resp = conn.getresponse()
            resp_body = resp.read()
            resp_hdrs = [f"{k}: {v}" for k, v in resp.getheaders() if k.lower() not in ("transfer-encoding", "connection", "content-length")]
            resp_hdrs.append(f"Content-Length: {len(resp_body)}")
            head_bytes = (f"HTTP/1.1 {resp.status} {resp.reason}\r\n" + "\r\n".join(resp_hdrs) + "\r\n\r\n").encode("latin1")
            tls_client.sendall(head_bytes + resp_body)
            conn.close()
    except Exception:
        pass
    finally:
        try:
            client_sock.close()
        except Exception:
            pass


def main():
    parser = argparse.ArgumentParser(description="捕获 DoubaoWork 客户端真实请求参数")
    parser.add_argument("--port", type=int, default=18923)
    parser.add_argument("--timeout", type=int, default=45)
    parser.add_argument("--restart-doubao", action="store_true", help="重启 DoubaoWork.exe 并注入代理完成捕获")
    args = parser.parse_args()

    ca_key, ca_cert = generate_ca()
    tmp_dir = tempfile.mkdtemp(prefix="doubao_probe_")
    cert_lock = threading.Lock()
    cert_cache = {}

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", args.port))
    srv.listen(64)
    srv.settimeout(1.0)
    print(f"[PROXY] Listening on 127.0.0.1:{args.port}")

    stop_flag = threading.Event()

    def accept_loop():
        while not stop_flag.is_set():
            try:
                cs, _ = srv.accept()
                threading.Thread(target=handle_client, args=(cs, ca_key, ca_cert, tmp_dir, cert_lock, cert_cache), daemon=True).start()
            except socket.timeout:
                continue
            except Exception:
                break

    threading.Thread(target=accept_loop, daemon=True).start()

    if args.restart_doubao and os.path.exists(DOUBAO_EXE):
        print("[APP] Restarting DoubaoWork.exe with --proxy-server ...")
        subprocess.run(["taskkill", "/F", "/IM", "DoubaoWork.exe"], capture_output=True)
        time.sleep(1.5)
        subprocess.Popen([
            DOUBAO_EXE,
            f"--proxy-server=http://127.0.0.1:{args.port}",
            "--ignore-certificate-errors",
        ])

    ok = captured_event.wait(timeout=args.timeout)
    stop_flag.set()
    srv.close()
    shutil.rmtree(tmp_dir, ignore_errors=True)

    if args.restart_doubao and os.path.exists(DOUBAO_EXE):
        subprocess.run(["taskkill", "/F", "/IM", "DoubaoWork.exe"], capture_output=True)
        time.sleep(1.0)
        subprocess.Popen([DOUBAO_EXE])

    if ok:
        print(f"[OK] Probe saved to {PROBE_FILE}")
        sys.exit(0)
    else:
        print("[FAIL] Timeout waiting for /alice/ug/campaign/ request")
        sys.exit(1)


if __name__ == "__main__":
    main()
