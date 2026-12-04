import base64
import json
import os
from dataclasses import dataclass
from pathlib import Path

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad
from app.config import Settings
from .atomic import OutputExists, atomic_target
from .tagger import output_path, tag_staged_audio

CORE = bytes.fromhex('687a4852416d736f356b496e62617857')
META = bytes.fromhex('2331346c6a6b5f215c5d2630553c2728')
BLOCK = 65536


def exact(stream, count):
    data = stream.read(count)
    if len(data) != count:
        raise ValueError('truncated NCM')
    return data


def uint(stream):
    return int.from_bytes(exact(stream, 4), 'little')


def field(stream, count, cap):
    if count > cap:
        raise ValueError('oversized NCM field')
    return exact(stream, count)


def aes(data, key, prefix):
    plain = unpad(AES.new(key, AES.MODE_ECB).decrypt(data), 16)
    if not plain.startswith(prefix):
        raise ValueError('invalid NCM prefix')
    return plain[len(prefix):]


def key_table(key):
    if not key:
        raise ValueError('empty NCM key')
    box = list(range(256))
    j = 0
    for i in range(256):
        j = (box[i] + j + key[i % len(key)]) & 255
        box[i], box[j] = box[j], box[i]
    return bytes(box[(box[j] + box[(box[j] + j) & 255]) & 255] for j in [*range(1, 256), 0])


def detect(data, fallback):
    if data.startswith(b'fLaC'):
        return 'flac'
    if data.startswith(b'ID3') or (len(data) >= 2 and data[0] == 255 and data[1] & 224 == 224):
        return 'mp3'
    if fallback in ('mp3', 'flac'):
        return fallback
    raise ValueError('unknown audio format')


@dataclass
class Decrypted:
    path: Path
    metadata: dict
    cover: bytes


@dataclass(frozen=True)
class NcmHeader:
    table: bytes
    metadata: dict
    cover: bytes
    offset: int


def _header(f, settings):
    if exact(f, 8) != b'CTENFDAM':
        raise ValueError('not an NCM file')
    exact(f, 2)
    encrypted = field(f, uint(f), 65536)
    table = key_table(aes(bytes(x ^ 0x64 for x in encrypted), CORE, b'neteasecloudmusic'))
    raw = field(f, uint(f), 4 * 1024 * 1024)
    metadata = {}
    if raw:
        payload = base64.b64decode(bytes(x ^ 0x63 for x in raw[22:]), validate=True)
        metadata = json.loads(aes(payload, META, b'music:').decode('utf-8'))
        if not isinstance(metadata, dict):
            raise ValueError('invalid metadata')
    exact(f, 5)
    frame, size = uint(f), uint(f)
    cover = field(f, size, settings.max_cover_bytes)
    f.seek(max(0, frame - size), os.SEEK_CUR)
    return NcmHeader(table, metadata, cover, f.tell())


def inspect_header(source: Path, settings: Settings):
    with source.open('rb') as stream:
        return _header(stream, settings)


def decrypt(
    source: Path, settings: Settings, playlist='NCM', *,
    header=None, tag=False, selected_cover=None, overwrite=True, check_source=None,
) -> Decrypted:
    with source.open('rb') as f:
        header = header or _header(f, settings)
        f.seek(header.offset)
        metadata, cover, table = header.metadata, header.cover, header.table
        mask = table * (BLOCK // 256)
        mask_int = int.from_bytes(mask, 'little')
        chunk = f.read(BLOCK)
        if not chunk:
            raise ValueError('missing audio')
        artists = metadata.get('artist')
        artists = artists if isinstance(artists, list) else []
        artist = ', '.join(str(a[0]) for a in artists if isinstance(a, list) and a) or '未知歌手'
        title = str(metadata.get('musicName') or source.stem)
        album = str(metadata.get('album') or '未知专辑')

        def decode(data):
            key = mask_int if len(data) == BLOCK else int.from_bytes(mask[:len(data)], 'little')
            return (int.from_bytes(data, 'little') ^ key).to_bytes(len(data), 'little')

        first = decode(chunk)
        ext = detect(first, metadata.get('format'))
        path = output_path(settings, playlist, artist, album, title, ext)
        if not overwrite and path.exists():
            raise OutputExists(path)
        with atomic_target(path, overwrite=overwrite) as tmp:
            with tmp.open('wb') as out:
                out.write(first)
                while chunk := f.read(BLOCK):
                    out.write(decode(chunk))
            if tag:
                tag_staged_audio(tmp, ext, title, artist, album, selected_cover)
            if check_source:
                check_source()
    return Decrypted(path, metadata, cover)
