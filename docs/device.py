"""在本机浏览器访问个人渲染主机。Python 3.10+，仅使用标准库。"""

import argparse
import hashlib
import http.client
import ipaddress
import json
import re
import ssl
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

BLOCK = 128 * 1024
PRIVATE = tuple(
    ipaddress.ip_network(net)
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "127.0.0.1/32")
)
ROUTES = {
    "GET": re.compile(
        r"/(?:docs|openapi\.json|healthz|static(?:-offline-docs)?/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*"
        r"|v1/(?:pool|jobs(?:/[a-f0-9]{32}(?:/result)?)?))?"
    ),
    "POST": re.compile(r"/v1/jobs"),
    "DELETE": re.compile(r"/v1/jobs/[a-f0-9]{32}"),
}


@dataclass(frozen=True)
class Target:
    host: str
    port: int
    fingerprint: str
    context: ssl.SSLContext


def load_target(directory: Path) -> Target:
    config = json.loads((directory / "connection.json").read_text(encoding="utf-8"))
    url = urlsplit(config["url"])
    if (
        url.scheme != "https"
        or url.username is not None
        or url.password is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or not url.hostname
        or url.port == 0
    ):
        raise ValueError("连接包里的 HTTPS 地址格式不正确")
    ip = ipaddress.IPv4Address(url.hostname)
    if not any(ip in net for net in PRIVATE):
        raise ValueError("连接包必须指定渲染主机的内网 IPv4 地址")
    pem = (directory / "server.pem").read_text(encoding="ascii").strip()
    fp = config["fingerprint"].replace(":", "").strip().lower()
    if (
        pem.count("-----BEGIN CERTIFICATE-----") != 1
        or hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest() != fp
    ):
        raise ValueError("连接包内的证书与指纹不符，请从主机重新获取")
    # Trust only this bundle. Do not change the OS trust store.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.hostname_checks_common_name = False
    context.load_verify_locations(cadata=pem)
    context.verify_flags |= getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
    return Target(str(ip), url.port or 443, fp, context)


class Connection(http.client.HTTPSConnection):
    def __init__(self, target):
        self.expected = target.fingerprint
        super().__init__(target.host, target.port, context=target.context, timeout=90)

    def connect(self):
        # Called before sending any HTTP credentials, also upon reconnect.
        super().connect()
        if hashlib.sha256(self.sock.getpeercert(binary_form=True)).hexdigest() != self.expected:
            self.close()
            raise ssl.SSLError("远端证书指纹不符")


class Handler(BaseHTTPRequestHandler):
    timeout = 90

    def log_message(self, *args):
        pass  # Keep file names, query strings and credentials out of logs.

    def reject(self, status, message):
        body = json.dumps({"detail": message}, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def forward(self):
        expected = f"127.0.0.1:{self.server.server_port}"
        origins = self.headers.get_all("Origin", [])
        if self.headers.get_all("Host") != [expected] or (origins and origins != ["http://" + expected]):
            return self.reject(403, "请使用启动窗口里的本机地址")
        path = self.path.split("?", 1)[0]
        if not ROUTES[self.command].fullmatch(path) or self.requestline.split()[1] != self.path:
            return self.reject(404, "无此接口")
        if "Transfer-Encoding" in self.headers or len(self.headers.get_all("Content-Length", [])) > 1:
            return self.reject(400, "请求体长度不明确")
        length = self.headers.get("Content-Length", "0")
        if not re.fullmatch(r"[0-9]{1,12}", length):
            return self.reject(400, "请求体长度无效")
        remaining = int(length)
        headers = {"Connection": "close"}
        if self.command == "POST":
            if not 0 < remaining <= 32 * 1024**3:
                return self.reject(413, "文件不能为空或超过 32 GiB")
            if self.headers.get_content_type() != "application/octet-stream":
                return self.reject(415, "请选择二进制文件")
            headers.update({"Content-Type": "application/octet-stream", "Content-Length": str(remaining)})
        elif remaining:
            return self.reject(400, "此接口不接收文件")
        if path.startswith("/v1/") and "Authorization" in self.headers:
            auth = self.headers.get_all("Authorization")
            if len(auth) != 1 or not re.fullmatch(r"Bearer [!-~]+", auth[0], re.IGNORECASE):
                return self.reject(401, "请检查设备密钥")
            headers["Authorization"] = auth[0]

        remote = Connection(self.server.target)
        started = False
        try:
            remote.request(self.command, self.path, headers=headers)
            while remaining:
                data = self.rfile.read(min(BLOCK, remaining))
                if not data:
                    return
                remote.send(data)
                remaining -= len(data)
            with remote.getresponse() as response:
                if 300 <= response.status < 400:
                    return self.reject(502, "渲染主机返回了意外的重定向")
                started = True
                self.send_response(response.status)
                for header in (
                    "Content-Type",
                    "Content-Disposition",
                    "Content-Security-Policy",
                    "Referrer-Policy",
                    "X-Content-Type-Options",
                    "WWW-Authenticate",
                ):
                    value = response.getheader(header)
                    if value is not None:
                        self.send_header(header, value)
                if response.length is not None:
                    self.send_header("Content-Length", str(response.length))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                while data := response.read(BLOCK):
                    self.wfile.write(data)
        except ssl.SSLError:
            if not started:
                self.reject(502, "无法验证主机证书。请核对时间或从主机重新获取连接包。")
        except (OSError, http.client.HTTPException):
            if not started:
                self.reject(502, "连不上渲染主机，请检查主机、网络和端口。")
        finally:
            remote.close()

    do_GET = do_POST = do_DELETE = forward


def build_server(target: Target) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.target = target
    return server


def main():
    parser = argparse.ArgumentParser(description="在这台电脑上打开个人渲染队列")
    parser.add_argument("--no-open", action="store_true", help="只打印本机入口，不打开浏览器")
    args = parser.parse_args()
    target = load_target(Path(__file__).resolve().parent)
    with build_server(target) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        print(
            f"渲染主机  https://{target.host}:{target.port}\n控制台  {url}/\n接口文档  {url}/docs", flush=True
        )
        print("请保持此窗口打开。设备密钥只在网页输入，按 Ctrl+C 退出。", flush=True)
        if not args.no_open:
            webbrowser.open(url + "/")
        server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise SystemExit(f"无法启动，请从渲染主机重新获取完整连接包。{exc}") from None
