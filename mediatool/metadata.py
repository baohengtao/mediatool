import json
import re
import subprocess
from pathlib import Path

import ffmpeg
import pendulum
from exiftool import ExifToolHelper

et = ExifToolHelper()


class FFmpegMeta:
    KEEP_META_KWARGS: dict[str, str] = {
        'movflags': '+use_metadata_tags',
        'map_metadata': '0'
    }
    KEEP_META: list[str] = [
        '-movflags', '+use_metadata_tags',
        '-map_metadata', '0']

    KEEP_META_WITH_FASTSTART: list[str] = [
        '-movflags', '+use_metadata_tags+faststart',
        '-map_metadata', '0']

    REMOVE_SOUND_KWARGS: dict[str, str] = KEEP_META_KWARGS | {
        'metadata:g:0': 'loudness=',
        'metadata:g:1': 'loudnorm='
    }
    REMOVE_SOUND: list[str] = KEEP_META + [
        '-metadata', 'loudness=', '-metadata', 'loudnorm=']


def get_meta_patch(metadata: dict) -> dict:
    from aweme.model import Liver
    patch = {}
    for k, v in metadata.items():
        if not isinstance(v, str):
            continue
        if re.match(r'^\d{4}:\d{2}:\d{2}\s\d{2}:\d{2}:\d{2}$', v):
            v = pendulum.from_format(
                v, 'YYYY:MM:DD HH:mm:ss', tz='local').to_iso8601_string()
            patch[k] = v
        elif re.match(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+[+-]\d{2}:\d{2}$', v):
            v = pendulum.from_format(
                v, 'YYYY-MM-DD[T]HH:mm:ss.SSSSSSZZ').format('YYYY-MM-DD[T]HH:mm:ssZZ')
            patch[k] = v
    if metadata.get('supplier_name') == 'AwemeLive':
        if (liver := Liver.get_or_none(id=metadata['supplier_id'])) and liver.is_troupe:
            if liver.username != metadata.get('artist'):
                patch['artist'] = liver.username
    return patch


def _meta_to_write(video: Path) -> dict:
    ori = read_metadata(video, with_sound=True, fix_mode=True)
    if xmp := get_xmp(video, with_sound=True):
        metadata = convert_xmp_to_metadata(xmp)
        for k in ['comment', 'comment-eng']:
            if ori.pop(k, None) == metadata.get('loudnorm'):
                metadata[k] = ''
        assert not ori
        return metadata | get_meta_patch(metadata)
    return get_meta_patch(ori)


def fix_meta(video: Path):
    if not (metadata := _meta_to_write(video)):
        return
    dst = video.with_stem(video.stem+'_fixed')
    cmd = ['ffmpeg', '-i', video]
    cmd += get_metadata_args(metadata, keep_sound=True)
    cmd += ['-c', 'copy', dst]
    subprocess.run(cmd, check=True)


def convert_xmp_to_metadata(xmp: dict[str, str]) -> dict[str, str]:
    maps = {
        'XMP:Title': 'title',
        'XMP:Artist': 'artist',
        'XMP:Type': 'genre',
        'XMP:ResourceID': 'bv_id',
        'XMP:Caption': 'caption',
        'XMP:Description': 'description',
        'XMP:DateCreated': 'creation_time',
        'XMP:ImageUniqueID': 'unique_id',
        'XMP:ImageCreatorName': 'creator_name',
        'XMP:ImageCreatorID': 'creator_id',
        'XMP:ImageSupplierID': 'supplier_id',
        'XMP:ImageSupplierName': 'supplier_name',
        'XMP:BlogURL': 'blog_url',
        'XMP:URLUrl': 'url',
        'XMP:Volume': 'loudness',
        'QuickTime:Information': 'loudnorm',
        'Rotation': 'rotation'
    }
    res = {maps[k]: v for k, v in xmp.items()}
    assert len(res) == len(xmp)
    if t := res.get('creation_time'):
        res['creation_time'] = pendulum.from_format(
            t, 'YYYY:MM:DD HH:mm:ss', tz='local').to_iso8601_string()
    return res


def read_metadata_sidecar(path: Path) -> dict[str, str]:
    if not path.is_file():
        path = path/'meta.json'
    meta = {}
    if (file := path.with_name('xmp.json')).exists():
        meta: dict = json.loads(file.read_text())
        meta = convert_xmp_to_metadata(meta)
    if (file := path.with_name('meta.json')).exists():
        assert not meta
        meta = json.loads(file.read_text())
    if (file := path.with_suffix('.json')).exists():
        x = json.loads(file.read_text())
        assert meta | x == x | meta
        meta |= x
    return meta


def read_metadata(video: Path, with_sound: bool, fix_mode: bool = False) -> dict[str, str]:
    if not fix_mode and (x := get_xmp(video, with_sound=True)):
        raise ValueError(x)
    tags: dict[str, str] = ffmpeg.probe(video)['format']['tags']
    for k in ['major_brand', 'minor_version', 'compatible_brands', 'encoder']:
        tags.pop(k, None)
    if not with_sound:
        tags.pop('loudness', None)
        tags.pop('loudnorm', None)
    if 'creation_time' in tags:
        tags['creation_time'] = tags['creation_time'].split(';')[1]
    return tags


def get_metadata_args(metadata: dict[str, str], keep_sound: bool) -> list[str]:
    metadata = metadata | get_meta_patch(metadata)
    if not keep_sound:
        empty_sound = {'loudness': '', 'loudnorm': ''}
        assert metadata | empty_sound == empty_sound | metadata
        metadata |= empty_sound
    args = FFmpegMeta.KEEP_META.copy()
    for k, v in metadata.items():
        args += ["-metadata", f"{k}={v}"]
    return args


def write_metadata(video: Path, metadata: dict[str, str], overwrite: bool = True) -> Path:
    if not metadata:
        return
    dst = video.with_stem(video.stem+'_with_meta')
    cmd = ['ffmpeg', '-i', video]
    cmd += get_metadata_args(metadata, keep_sound=True)
    cmd += ['-c', 'copy', dst]
    subprocess.run(cmd, check=True)
    if overwrite:
        return dst.rename(video)
    return dst


def get_xmp(img: Path, with_sound: bool = False):
    if img.suffix == '.ts':
        return {}
    meta = et.get_metadata(img)[0]
    xmp = {k: v for k, v in meta.items() if k.startswith('XMP:')
           and k not in ['XMP:XMPToolkit', 'XMP:Volume']}
    if with_sound:
        xmp |= {k: v for k, v in meta.items() if k in [
            'XMP:Volume', 'QuickTime:Information']}
    return xmp
