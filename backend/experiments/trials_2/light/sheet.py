"""contact sheet: sheet.py OUT COLS W H file... (label = stem)"""
import sys; from pathlib import Path; from PIL import Image, ImageDraw, ImageFont
out, cols, w, h = sys.argv[1], *map(int, sys.argv[2:5]); fs=sys.argv[5:]
rows=-(-len(fs)//cols); s=Image.new("RGB",(cols*w,rows*h)); d=ImageDraw.Draw(s); f=ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",max(11,h//11))
for i,p in enumerate(fs):
    s.paste(Image.open(p).convert("RGB").resize((w,h)),(i%cols*w,i//cols*h)); d.text((i%cols*w+3,i//cols*h+2),Path(p).stem,font=f,fill=(255,255,0),stroke_width=2,stroke_fill=(0,0,0))
s.save(out)
