"""Stills of the air on a picture, without ffmpeg: python quick.py OUT picture air[:amount[:size]] [frame] ..."""
import sys, time
from PIL import Image
import air
from story_video_lab import Light
def still(pic, kind, amount=1.0, size=1.0, n=100, frames=720, panes=None):
    img=Image.open(pic).convert("RGB")
    if img.size!=(1920,1080): img=img.resize((1920,1080))
    look=air.Look("x",pic,kind,amount=amount,size=size,panes=panes)
    seen=air.see(img); a=air.make_air(look,frames,seen.light)
    t=time.process_time(); m=a.frame(n); dt=time.process_time()-t
    goal=air.veil(img,kind)
    if kind=="fireflies": goal=Image.new("RGB",img.size,(240,255,120))
    if kind=="dust": goal=Image.new("RGB",img.size,(255,219,168))
    if kind=="pane":
        b=air.wet(img,amount=amount); b.paste((0,0,0),(0,0),m.crop((0,1080,1920,2160))); b.paste(goal,(0,0),m.crop((0,0,1920,1080))); return b,seen,dt
    if m.size!=img.size: m=m.resize(img.size,Image.BILINEAR)
    if panes: 
        from PIL import ImageChops
        m=ImageChops.multiply(m,air.behind(img,panes))
    return Image.composite(goal,img,m),seen,dt
if __name__=="__main__":
    out=sys.argv[1]; rows=[]
    for a in sys.argv[2:]:
        pic,k=a.split(","); p=k.split(":")
        im,seen,dt=still(pic,p[0],*(float(x) for x in p[1:3]))
        print(a,seen,f"{dt*1000:.0f} ms"); rows.append(im.resize((960,540),Image.LANCZOS))
    c=2; sh=Image.new("RGB",(960*c,540*((len(rows)+1)//c)))
    for i,r in enumerate(rows): sh.paste(r,(i%c*960,i//c*540))
    sh.save(out,quality=92)
