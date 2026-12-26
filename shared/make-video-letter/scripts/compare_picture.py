"""Check the primary video stream of a stream-copy dub. No media is written."""
import argparse
import json
from fractions import Fraction
from pathlib import Path
import subprocess
import sys

PROPS = (
    "codec_name", "width", "height", "sample_aspect_ratio", "pix_fmt",
    "color_range", "color_space", "color_transfer", "color_primaries",
    "extradata_hash", "side_data_list",
)

def read_movie(filename):
    path = Path(filename).resolve(strict=True)
    if not path.is_file():
        raise ValueError("需要本地视频文件")
    fields = (
        "stream=index,codec_type,time_base,start_pts,duration_ts," +
        ",".join(PROPS[:-1]) + ":stream_side_data=rotation,displaymatrix" +
        ":packet=pts,duration,data_hash"
    )
    run = subprocess.run(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-select_streams", "V", "-show_packets",
         "-show_streams", "-show_data_hash", "sha256", "-show_entries", fields,
         "-of", "json", str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False
    )
    if run.returncode or run.stderr.strip():
        raise ValueError("无法完整读取 " + path.name + " 的视频轨")
    result = json.loads(run.stdout)
    tracks = result.get("streams", [])
    if len(tracks) != 1:
        raise ValueError("要求恰好一个非封面视频轨，检测到 %d 个" % len(tracks))
    track = tracks[0]
    base = Fraction(track["time_base"])
    if base <= 0:
        raise ValueError("时间基无效")
    start = int(track["start_pts"]) * base
    end = start + int(track["duration_ts"]) * base
    packets = result.get("packets", [])
    if not packets or end <= start:
        raise ValueError("缺少视频数据或有效时长")
    # Decode order can differ even when the display order matches.
    packets.sort(key=lambda pkt:int(pkt["pts"]))
    hashes = [pkt["data_hash"] for pkt in packets]
    times = [int(pkt["pts"]) * base for pkt in packets]
    durations = [int(pkt["duration"]) * base if pkt.get("duration") not in (None, "N/A")
                 else None for pkt in packets]
    if len(set(times)) != len(times) or max(times) >= end:
        raise ValueError("呈现时间重复或超出流边界，需要解码复查")
    props = {key:track.get(key) for key in PROPS}
    return dict(props=props, start=start, end=end, hashes=hashes, times=times,
                durations=durations, last=end-max(times))

def describe(values):
    return {"视频包数":len(values["hashes"]), "起点秒":str(values["start"]),
            "终点秒":str(values["end"]), "末包呈现至轨尾秒":str(values["last"]),
            "带时长的包数":sum(d is not None for d in values["durations"])}

def first_diff(left, right):
    for i, (a,b) in enumerate(zip(left,right)):
        if a != b:
            return i
    if len(left) != len(right):
        return min(len(left),len(right))
    return None

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original")
    parser.add_argument("dub")
    args = parser.parse_args()
    try:
        a, b = (read_movie(p) for p in (args.original, args.dub))
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        print("未完成核验，%s" % exc, file=sys.stderr)
        return 2
    mismatches = {}
    for name, key in (("码流", "hashes"), ("呈现时刻", "times"), ("包时长", "durations")):
        i = first_diff(a[key],b[key])
        if i is not None:
            mismatches[name+"首个差异包序号（按呈现顺序从零起）"] = i
    for name, key in (("起点","start"),("终点","end"),("末包至轨尾","last")):
        if a[key] != b[key]:
            mismatches[name] = [str(a[key]),str(b[key])]
    props = [k for k in PROPS if a["props"][k] != b["props"][k]]
    if props:
        mismatches["轨道参数"] = props
    print(json.dumps({"原版":describe(a), "换声版":describe(b),
                      "检查项一致": not mismatches, "差异":mismatches},
                     indent=2, ensure_ascii=False))
    return int(bool(mismatches))

if __name__ == "__main__":
    sys.exit(main())
