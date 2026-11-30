from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

LAN_RANGES = tuple(IPv4Network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path.home() / "Library/Application Support/PrintStudio/data"
    lan_host: str = "127.0.0.1"
    lan_cidr: str | None = None
    port: int = 8765
    admin_port: int = 8766
    allow_http: bool = False
    tls_cert: Path | None = None
    tls_key: Path | None = None
    profile: Path | None = None
    max_file_bytes: int = 50 * 1024 * 1024
    min_free_bytes: int = 256 * 1024 * 1024
    max_pages: int = 300
    max_pixels: int = 40_000_000

    def __post_init__(self):
        address = IPv4Address(self.lan_host)
        if any(not 1 <= port <= 65535 for port in (self.port, self.admin_port)):
            raise ValueError("端口必须在 1–65535")
        if self.port == self.admin_port:
            raise ValueError("设备与管理端口必须不同")
        if (self.tls_cert is None) != (self.tls_key is None):
            raise ValueError("TLS 证书和私钥必须一起指定")
        if self.allow_http and self.tls_cert is not None:
            raise ValueError("可信 LAN 明文模式与 TLS 不能同时启用")
        if self.tls_cert and not (self.tls_cert.is_file() and self.tls_key.is_file()):
            raise ValueError("TLS 证书或私钥文件不存在")
        if address == IPv4Address("127.0.0.1"):
            if self.lan_cidr is not None:
                raise ValueError("仅本机监听时无需指定 LAN 网段")
            return
        if not self.lan_cidr:
            raise ValueError("LAN 服务需要指定受信任的私有网段")
        network = IPv4Network(self.lan_cidr)
        if address not in network or not any(network.subnet_of(range_) for range_ in LAN_RANGES):
            raise ValueError("LAN 地址须属于指定的 RFC 1918 私有网段")
        if not self.allow_http and self.tls_cert is None:
            raise ValueError("LAN 服务需要可信 TLS 或显式开启可信家庭网络明文模式")

    @property
    def transport(self) -> str:
        return "https" if self.tls_cert else "http"

    @property
    def base_url(self) -> str:
        return f"{self.transport}://{self.lan_host}:{self.port}"

    def allows_peer(self, peer: str) -> bool:
        try:
            address = IPv4Address(peer)
        except ValueError:
            return False
        return address.is_loopback or (
            self.lan_cidr is not None and address in IPv4Network(self.lan_cidr)
        )
