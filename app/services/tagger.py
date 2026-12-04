import re
import shutil
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, ID3NoHeaderError, TIT2, TPE1, TALB, APIC
from app.config import Settings
from .atomic import atomic_target


def clean_name(value, limit=180):
    value = ''.join('_' if c in '/\\:*?"<>|' or unicodedata.category(c) == 'Cc' else c for c in str(value))
    value = value.strip(' .').encode()[:limit].decode(errors='ignore').rstrip(' .') or '_'
    if re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?', value, re.I):
        value = '_' + value.encode()[:limit-1].decode(errors='ignore')
    return value


def output_path(settings, playlist, artist, album, title, ext):
    if ext not in ('flac', 'mp3'):
        raise ValueError('unsupported audio format')
    artist, album, title, playlist = map(clean_name, (artist, album, title, playlist))
    if settings.folder_structure == 'playlist':
        directory, stem = settings.music_dir / playlist, f'{artist} - {title}'
    else:
        directory, stem = settings.music_dir / artist / album, title
    path = directory / (clean_name(stem, 179-len(ext)) + '.' + ext)
    if not path.resolve().is_relative_to(settings.music_dir.resolve()):
        raise ValueError('output outside music root')
    return path


def mime(data):
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'


async def choose_cover(embedded, album_pic, settings: Settings, client: httpx.AsyncClient):
    if embedded and mime(embedded):
        return embedded
    try:
        if not album_pic or urlsplit(album_pic).hostname not in {'p1.music.126.net','p2.music.126.net','p3.music.126.net','p4.music.126.net'}:
            return None
        url = httpx.URL(album_pic).copy_with(scheme='https')
        if url.port not in (None, 443) or url.userinfo:
            return None
        async with client.stream('GET', url, timeout=settings.cover_timeout, follow_redirects=False) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > settings.max_cover_bytes:
                    return None
                data.extend(chunk)
            return bytes(data) if mime(data) else None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return None


def write_tags(path: Path, title, artist, album, cover=None):
    with atomic_target(path) as tmp:
        shutil.copyfile(path, tmp)
        tag_staged_audio(tmp, path.suffix[1:].lower(), title, artist, album, cover)


def tag_staged_audio(tmp: Path, ext: str, title, artist, album, cover=None):
    """Edit an unpublished temporary file. The caller owns atomic publication."""
    image_type = mime(cover) if cover else None
    if ext == 'flac':
        audio = FLAC(tmp)
        audio['title'], audio['artist'], audio['album'] = title, artist, album
        if image_type:
            pic = Picture()
            pic.type, pic.mime, pic.data = 3, image_type, cover
            audio.clear_pictures()
            audio.add_picture(pic)
        audio.save()
    elif ext == 'mp3':
        try:
            tags = ID3(tmp)
        except ID3NoHeaderError:
            tags = ID3()
        for frame, value in ((TIT2, title), (TPE1, artist), (TALB, album)):
            tags.add(frame(encoding=3, text=value))
        if image_type:
            tags.delall('APIC')
            tags.add(APIC(encoding=3, mime=image_type, type=3, desc='', data=cover))
        tags.save(tmp, v2_version=4)
    else:
        raise ValueError('unsupported audio format')
