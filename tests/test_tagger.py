import asyncio
import httpx
import pytest
from mutagen.id3 import ID3
from mutagen.flac import FLAC
from app.config import Settings
from app.services.tagger import clean_name, output_path, write_tags, choose_cover

PNG = b'\x89PNG\r\n\x1a\nfixture'
JPEG = b'\xff\xd8\xfffixture'


@pytest.mark.parametrize('layout', ['playlist', 'artist_album'])
def test_paths(tmp_path, layout):
    cfg = Settings(music_dir=tmp_path, folder_structure=layout)
    path = output_path(cfg, '../歌单', '歌手', '专辑', '歌'*200, 'flac')
    assert path.is_relative_to(tmp_path)
    assert all(len(part.encode()) <= 180 for part in path.relative_to(tmp_path).parts)
    assert clean_name(' .a/b:\x01. ') == 'a_b__'
    assert clean_name('..') == '_'
    assert path.parent == (tmp_path/'_歌单' if layout == 'playlist' else tmp_path/'歌手'/'专辑')


@pytest.mark.parametrize('ext,cover,mime', [('flac', PNG, 'image/png'), ('mp3', JPEG, 'image/jpeg')])
def test_tag_roundtrip(tmp_path, ext, cover, mime):
    path = tmp_path / ('song.'+ext)
    # Minimal FLAC STREAMINFO with 44100 Hz, stereo, 16 bits/sample.
    info = b'\x10\x00'*2 + bytes(6) + ((44100<<44)|(1<<41)|(15<<36)).to_bytes(8,'big') + bytes(16)
    path.write_bytes(b'fLaC\x80\x00\x00\x22'+info if ext == 'flac' else b'\xff\xfb'+bytes(510))
    write_tags(path, '标题', '歌手', '专辑', cover)
    if ext == 'flac':
        tags = FLAC(path)
        assert [tags[k][0] for k in ('title','artist','album')] == ['标题','歌手','专辑']
        picture, = tags.pictures
    else:
        tags = ID3(path)
        assert tags.version == (2,4,0)
        assert [tags[k].text[0] for k in ('TIT2','TPE1','TALB')] == ['标题','歌手','专辑']
        picture, = tags.getall('APIC')
    assert (picture.mime, picture.data) == (mime, cover)


def test_failed_tag_preserves_original(tmp_path):
    from mutagen.flac import FLACNoHeaderError
    path = tmp_path/'bad.flac'
    path.write_bytes(b'broken')
    with pytest.raises(FLACNoHeaderError):
        write_tags(path, 'a', 'b', 'c')
    assert path.read_bytes() == b'broken' and not list(tmp_path.glob('*.tmp'))


def test_cover_selection():
    async def check():
        calls = []
        def fetch(request):
            calls.append(request)
            return httpx.Response(200 if request.url.path == '/ok' else 404, content=PNG)
        async with httpx.AsyncClient(transport=httpx.MockTransport(fetch)) as client:
            cfg = Settings()
            url = 'https://p1.music.126.net/'
            assert await choose_cover(JPEG, url+'ok', cfg, client) == JPEG and not calls
            assert await choose_cover(None, url+'ok', cfg, client) == PNG
            assert await choose_cover(None, url+'404', cfg, client) is None
    asyncio.run(check())
