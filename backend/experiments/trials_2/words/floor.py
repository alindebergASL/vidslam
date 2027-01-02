import resource, subprocess, test_blink_steady as tb
from app.services import renderer, story_compose as sc
def run(n, extra=[]):
    r=resource.getrusage(resource.RUSAGE_CHILDREN); a=r.ru_utime+r.ru_stime
    subprocess.run(["ffmpeg","-y","-nostdin","-v","error","-framerate","30","-i","pictures/lake.png","-filter_complex",f"[0:v]{sc._HELD}[v]","-map","[v]",*tb.steady(20)(1080,grain=False,gop=n),*extra,"-frames:v",str(n),"work/f.mp4"],check=True)
    r=resource.getrusage(resource.RUSAGE_CHILDREN); return round(r.ru_utime+r.ru_stime-a,2)
print("held picture, cpu s for 1, 30, 240, 900 pictures:", run(1), run(30), run(240), run(900))
