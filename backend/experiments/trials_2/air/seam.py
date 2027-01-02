"""Is the loop's seam different from any other second's start? Mean and largest change between neighbouring pictures."""
import re, subprocess, sys
def steps(path, a, b):
    o = subprocess.run(["ffmpeg","-nostdin","-v","error","-threads","2","-ss",str(a),"-t",str(b-a),"-i",path,"-vf",
        "format=gray,tblend=all_mode=difference,signalstats,metadata=print:file=-","-f","null","-"],capture_output=True,text=True).stdout
    return [(float(x),float(y)) for x,y in zip(re.findall(r"YAVG=(\S+)",o), re.findall(r"YMAX=(\S+)",o))]
if __name__ == "__main__":
    for p in sys.argv[1:]:
        s = steps(p, 15, 32)
        at = {450 + j + 1: v[0] for j, v in enumerate(s)}  # the step INTO that picture; the loop comes round at picture 720
        inner = sorted(v for n, v in at.items() if n % 120)
        heads = [v for n, v in at.items() if n % 120 == 0 and n != 720]
        print(f"{p.split('/')[-1]}: seam {at[720]:.3f} | other pieces' starts {min(heads):.3f}-{max(heads):.3f} | between {inner[0]:.3f}-{inner[-1]:.3f} (median {inner[len(inner)//2]:.3f})", flush=True)
