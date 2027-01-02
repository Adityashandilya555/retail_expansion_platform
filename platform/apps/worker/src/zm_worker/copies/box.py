"""A dump is closed before it leaves the worker (issue 701): with a public key, so whoever gets into
AWS or the worker can't read one. The private key is only in the password manager.

The form: `ZMC1`, the length of the wrapped key (2 bytes), a fresh AES-256 key wrapped with
RSA-OAEP, 8 bytes of nonce, then pieces: 4 bytes of length and the piece under AES-GCM. A piece's
place and whether it is the last are part of what is authenticated, so none can be left out, moved
or cut off unseen."""

import os
import struct
from collections.abc import AsyncIterator

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"ZMC1"
PIECE = 1024 * 1024
_OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


class CantOpen(Exception):
    """Not one of ours, another key's, or changed on the way."""


def new_pair() -> tuple[str, str]:
    """(public, private) as PEM. Only the public one goes to the worker."""
    private = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    return (
        private.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode(),
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
    )


def _public(pem: str) -> rsa.RSAPublicKey:
    # Railway keeps a variable on one line: written with \n it is a PEM all the same
    key = serialization.load_pem_public_key(pem.replace("\\n", "\n").encode())
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 3072:
        raise ValueError("BACKUP_PUBLIC_KEY isn't an RSA key of 3072 bits or more")
    return key


async def close(chunks: AsyncIterator[bytes], public_pem: str) -> AsyncIterator[bytes]:
    public = _public(public_pem)  # before anything is read
    key, nonce = AESGCM.generate_key(256), os.urandom(8)
    wrapped = public.encrypt(key, _OAEP)
    yield MAGIC + struct.pack(">H", len(wrapped)) + wrapped + nonce
    aes, held, n = AESGCM(key), bytearray(), 0

    def piece(data: bytes, last: bool) -> bytes:
        nonlocal n
        sealed = aes.encrypt(nonce + struct.pack(">I", n), data, b"last" if last else b"more")
        n += 1
        return struct.pack(">I", len(sealed)) + sealed

    async for chunk in chunks:
        held += chunk
        while len(held) > PIECE:  # one is kept back: the last has to say that it is
            yield piece(bytes(held[:PIECE]), False)
            del held[:PIECE]
    yield piece(bytes(held), True)


async def open_(chunks: AsyncIterator[bytes], private_pem: str) -> AsyncIterator[bytes]:
    private = serialization.load_pem_private_key(private_pem.encode(), password=None)
    if not isinstance(private, rsa.RSAPrivateKey):
        raise CantOpen("That isn't the private key of the copies")
    held, ended = bytearray(), False

    async def take(size: int) -> bytes:
        nonlocal ended
        while len(held) < size and not ended:
            try:
                held.extend(await anext(chunks))
            except StopAsyncIteration:
                ended = True
        if len(held) < size:
            raise CantOpen("The copy is cut off")
        data = bytes(held[:size])
        del held[:size]
        return data

    if await take(4) != MAGIC:
        raise CantOpen("This isn't a copy of ours")
    wrapped = await take(struct.unpack(">H", await take(2))[0])
    try:
        aes = AESGCM(private.decrypt(wrapped, _OAEP))
    except ValueError:
        raise CantOpen("The copy was closed for another key") from None
    nonce, n = await take(8), 0
    while True:
        sealed = await take(struct.unpack(">I", await take(4))[0])
        at = nonce + struct.pack(">I", n)
        for mark in (b"more", b"last"):
            try:
                data = aes.decrypt(at, sealed, mark)
            except InvalidTag:
                continue
            break
        else:
            raise CantOpen("The copy was changed")
        yield data
        if mark == b"last":
            return
        n += 1
