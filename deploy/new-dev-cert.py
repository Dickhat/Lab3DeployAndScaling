import argparse
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path
import os

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


parser = argparse.ArgumentParser(description="Create a pinned self-signed TLS certificate for the lab.")
parser.add_argument("--ip", required=True, help="LAN IPv4/IPv6 address of the server PC")
parser.add_argument("--force", action="store_true", help="Replace existing files and change the pinned fingerprint")
args = parser.parse_args()

address = ip_address(args.ip)
directory = Path(__file__).resolve().parent / "certs"
directory.mkdir(parents=True, exist_ok=True)
certificate_file = directory / "fullchain.pem"
key_file = directory / "privkey.pem"

if (certificate_file.exists() or key_file.exists()) and not args.force:
    raise SystemExit("Certificate files already exist. Pass --force to replace them and update the phone pin.")

now = datetime.now(timezone.utc).replace(tzinfo=None)
key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, str(address))])
san = [x509.IPAddress(address), x509.IPAddress(ip_address("127.0.0.1")), x509.DNSName("localhost")]
certificate = (
    x509.CertificateBuilder()
    .subject_name(subject)
    .issuer_name(subject)
    .public_key(key.public_key())
    .serial_number(x509.random_serial_number())
    .not_valid_before(now - timedelta(minutes=5))
    .not_valid_after(now + timedelta(days=365))
    .add_extension(x509.SubjectAlternativeName(san), critical=False)
    .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
    .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
    .sign(key, hashes.SHA256())
)

key_file.write_bytes(
    key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
)
certificate_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
if os.name != "nt":
    key_file.chmod(0o600)

print("Certificate:", certificate_file)
print("Private key (do not distribute):", key_file)
print("SHA256 DER fingerprint:", certificate.fingerprint(hashes.SHA256()).hex().upper())
