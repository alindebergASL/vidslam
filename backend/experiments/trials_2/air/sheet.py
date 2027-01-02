import sys, subprocess
from PIL import Image, ImageDraw
def grab(v,t,w=960): 
    h=w*9//16; r=subprocess.run(["ffmpeg","-nostdin","-v","error","-threads","2","-ss",str(t),"-i",v,"-frames:v","1","-vf",f"scale={w}:{h}:flags=area,format=rgb24","-f","rawvideo","-"],capture_output=True).stdout
    return Image.frombytes("RGB",(w,h),r)
out,cols=sys.argv[1],int(sys.argv[2]); a=[x.split("@") for x in sys.argv[3:]]; w=1920//cols; h=w*9//16
sh=Image.new("RGB",(w*cols,h*-(-len(a)//cols)))
for i,(v,t) in enumerate(a):
    im=grab(v,float(t),w); ImageDraw.Draw(im).text((6,4),f"{v.split('/')[-1][:-4]} {t}s",fill=(255,80,80)); sh.paste(im,(i%cols*w,i//cols*h))
sh.save(out,quality=92)
