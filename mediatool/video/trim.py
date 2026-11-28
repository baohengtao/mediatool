import re
import subprocess
from pathlib import Path

import ffmpeg
from rich.prompt import Confirm, Prompt
from send2trash import send2trash
from typer import Typer

from mediatool import console
from mediatool.helper import (
    batch_processor,
    get_stream_info,
    merge_intervals,
    rename_video,
    secs_to_timestr,
    timestr_to_secs
)
from mediatool.metadata import (
    get_meta_patch,
    get_metadata_args,
    read_metadata,
    read_metadata_sidecar
)

from .concat import concat_ts

app = Typer()


@app.command(name='split')
@batch_processor()
def split_video(input_file: Path):
    meta, suffix = {}, input_file.suffix
    if input_file.suffix != '.ts':
        meta = read_metadata(input_file, with_sound=False)
    else:
        suffix = '.mp4'
    if meta_ := read_metadata_sidecar(input_file):
        assert meta_ | meta == meta | meta_
        meta |= meta_
    meta |= get_meta_patch(meta)
    if meta.get('title'):
        if Confirm.ask(f'{input_file} already has title, skip?', default=True):
            return
    console.log(f'file:"{input_file}"')
    i = 0
    while point := Prompt.ask(f'Enter time point {input_file}').strip():
        if re.search(r"[^0-9:\.\-]", point):
            console.log(f'{point} should be time point', style='error')
            continue
        if not (title := Prompt.ask(f'Enter title of {input_file}', default=meta.get('title', '')).strip()):
            continue
        for k in ['artist', 'genre', 'creation_time']:
            meta[k] = Prompt.ask(
                f'Enter {k} of {input_file}', default=meta.get(k, '')).strip()
        meta_part = meta | {'title': title}
        ss, to = point.split('-')
        part_path = input_file.with_name(f'{input_file.stem}_tmp{suffix}')
        run_split_command(input_file, part_path, ss, to, meta=meta_part)
        part_path = rename_video(part_path)
        console.log(f'Part {(i := i+1)} saved to {part_path}')
    if Confirm.ask('Delete original file?'):
        console.log(f'move to trash: {input_file}')
        send2trash(input_file)


@app.command(name='split-pure')
@batch_processor(recursive=False)
def split_video_pure(input_file: Path):
    while info := Prompt.ask(f'Enter time point {input_file}').strip():
        if '-' in info:
            ss, to = info.split('-')
        else:
            ss, to = '0', info
        run_split_command(input_file, ss=ss, to=to)


@app.command(name='split-multi')
@batch_processor(recursive=False)
def split_video_multi(input_file: Path):
    folder = input_file.with_name(input_file.stem)
    if folder.exists() and any(folder.iterdir()):
        console.log(f'{folder} already exists and not empty, skip...')
        return
    folder.mkdir(exist_ok=True)
    split_info = input_file.with_name(f'{input_file.stem}_split.txt')
    if split_info.exists():
        info = split_info.read_text()
    else:
        info = Prompt.ask(f'Enter time point {input_file}').strip()
        if not info:
            return
        split_info.write_text(info)

    points = ['']+info.split()+['']
    for ss, to in zip(points[:-1], points[1:]):
        part_path = (folder / f'{input_file.stem}'
                     f'_{ss}_{to}{input_file.suffix}')
        run_split_command(input_file, part_path, ss=ss, to=to)


@app.command(name='trim')
@batch_processor(recursive=False)
def trim_video_segments(video_path: Path):
    trim_info = video_path.with_name(f'{video_path.stem}_trim.txt')
    if trim_info.exists():
        segs = trim_info.read_text().split('\n')
    else:
        segs = []
        while info := Prompt.ask(f'Enter segment should be deleted: {video_path}').strip():
            segs.append(info)
        trim_info.write_text('\n'.join(segs))
    if not segs:
        return
    console.log(f'trim {segs}')
    segs = [[timestr_to_secs(x) for x in seg.split('-')] for seg in segs]
    segs = merge_intervals(segs)
    remains, ns = [], 0
    duration = float(ffmpeg.probe(video_path)['format']['duration'])
    for s, e in sorted(segs):
        assert s < e
        if s >= duration:
            break
        if ns < s:
            remains.append([ns, s])
        ns = max(ns, e)
    else:
        if ns < duration:
            remains.append([ns, duration])
    tmp_dir = video_path.with_suffix('.tmp')
    tmp_dir.mkdir(exist_ok=True)
    for i, (s, e) in enumerate(remains, start=1):
        part = tmp_dir/(video_path.stem+f'_part{i:02d}'+video_path.suffix)
        run_split_command(video_path, part, s, e)
    # if meta := get_xmp(video_path):
    #     (tmp_dir/'xmp.json').write_text(
    #         json.dumps(meta, indent=2, ensure_ascii=False))
    concat_ts(tmp_dir)


@app.command(name='fix-timestamp')
@batch_processor()
def fix_timestamp(video: Path):
    if pts := float(get_stream_info(video)['video'][0]['start_time']):
        console.log(f'{video}: start time {pts} is not zero', style='warning')
    else:
        console.log(f'skip {video}')
        return
    dst = video.with_stem(video.stem+'_ts_fixed')
    run_split_command(video, dst, pts)
    video.unlink()


def run_split_command(input_file: Path, output_file: Path = None,
                      ss: str | float = '', to: str | float = '', meta: dict = None) -> Path:
    ss = nearest_keyframe(input_file, ss) if ss else ''
    if output_file is None:
        output_file = input_file.with_stem(input_file.stem+'_'+ss+'_'+to)
    if isinstance(ss, str):
        ss = timestr_to_secs(ss) if ss else 0
    if isinstance(to, str):
        to = timestr_to_secs(to) if to else None
    # HYBRID SEEKING (Fast Jump + Accurate Scan)
    # 1. '-ss {delta} -i' jumps instantly to save time/SSD read.
    # 2. Second '-ss' creates a "buffer" to wake up the metadata engine.
    # 3. This forces FFmpeg to TRUNCATE chapters at the '-to' point,
    #    preventing ghost chapters from exceeding the video length.
    command = ['ffmpeg', '-ss', str(ss)]
    if to:
        command += ['-to', str(to)]
    command += ['-i', str(input_file), '-map', '0:v', '-map', '0:a', '-map', '0:s?',
                '-map', '-0:v:m:disposition:attached_pic']
    scodec = 'mov_text' if output_file.suffix == '.mp4' else 'srt'
    command += get_metadata_args(meta or {}, keep_sound=False)
    command += ['-c', 'copy', '-c:s', scodec, str(output_file)]
    print(f'Running:{" ".join(command)}')
    subprocess.run(command, check=True)
    return output_file


def nearest_keyframe(input_file: Path, target_time: float) -> str:
    """
    Returns nearest keyframe timestamp <= target_time in seconds
    using ffprobe via subprocess.
    """
    # Read a small window around target_time
    window = 10
    if isinstance(target_time, str):
        target_time = timestr_to_secs(target_time)
    read_start = max(0, target_time - window)
    read_interval = f"{read_start}%+{window+1}"

    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "v",
        "-skip_frame", "nokey",
        "-read_intervals", read_interval,
        "-show_entries", "frame=pts_time",
        "-of", "csv=p=0",
        str(input_file)
    ]
    print(' '.join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    print(result.stdout)
    keyframes = []
    for line in result.stdout.strip().splitlines():
        if m := re.match(r'\s*(\d+(?:\.\d+)?)', line):
            keyframes.append(float(m.group(1)))
    # Pick the largest keyframe <= target_time
    nearest = max((kf for kf in keyframes if kf <=
                  target_time), default=keyframes[0])
    if target_time < nearest:
        console.log(
            f'target_time {target_time}<nearest {nearest}, ignore...',
            style='error')
        nearest = target_time
    return secs_to_timestr(nearest)
