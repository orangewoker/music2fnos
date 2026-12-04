import base64
import json
import struct

import pytest
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from app.config import Settings
from app.services.ncm_decrypt import decrypt


def u32(n):
    return struct.pack('<I', n)


def sample(audio, meta, image, padding):
    key = b'fixture music key'
    def encrypt(body, password, mask):
        encrypted = AES.new(password, AES.MODE_ECB).encrypt(pad(body, 16))
        return bytes(x ^ mask for x in encrypted)
    core = encrypt(b'neteasecloudmusic' + key, b'hzHRAmso5kInbaxW', 0x64)
    blob = b''
    if meta is not None:
        ciphertext = encrypt(b'music:' + json.dumps(meta).encode(), bytes.fromhex('2331346c6a6b5f215c5d2630553c2728'), 0)
        blob = bytes(x ^ 0x63 for x in b"163 key(Don't modify):" + base64.b64encode(ciphertext))
    box = list(range(256))
    last = 0
    for i in range(256):
        last = (last + box[i] + key[i % len(key)]) % 256
        box[i], box[last] = box[last], box[i]
    payload = bytearray(audio)
    for i in range(len(payload)):
        j = (i+1) % 256
        a = box[j]
        payload[i] ^= box[(a + box[(a+j) % 256]) % 256]
    return (b'CTENFDAM\0\0' + u32(len(core)) + core + u32(len(blob)) + blob + bytes(5)
            + u32(len(image)+len(padding)) + u32(len(image)) + image + padding + payload)


@pytest.mark.parametrize('prefix,meta,image,padding,ext', [
    (b'fLaC', {'format':'mp3','musicName':'旧版'}, b'cover', b'', '.flac'),
    (b'ID3', None, b'', bytes(321), '.mp3'),
    (b'\xff\xfb', {}, b'img', bytes(11), '.mp3'),
    (b'other', {'format':'flac'}, b'', b'', '.flac'),
])
def test_decrypt(tmp_path, prefix, meta, image, padding, ext):
    audio = prefix + bytes(range(256))*517 + b'tail'
    source = tmp_path / 'input.ncm'
    source.write_bytes(sample(audio, meta, image, padding))
    result = decrypt(source, Settings(music_dir=tmp_path/'music'))
    assert result.path.read_bytes() == audio
    assert result.path.suffix == ext
    assert result.cover == image and result.metadata == (meta or {})
    assert not list(tmp_path.rglob('*.tmp'))


@pytest.mark.parametrize('bad', [b'bad', b'CTENFDAM\0\0'+u32(2**32-1), sample(b'', None, b'', b'')])
def test_invalid(tmp_path, bad):
    source = tmp_path/'bad.ncm'
    source.write_bytes(bad)
    with pytest.raises(ValueError):
        decrypt(source, Settings(music_dir=tmp_path/'out'))
    assert not (tmp_path/'out').exists()
