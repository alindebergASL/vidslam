"""The encoder setting that stops the blink (see test_blink.py): the same quality for the same pixels, whatever moves around them."""
from app.services import renderer
plain = renderer._video_args
def steady(crf):
    def args(side, *, grain, gop, keys=None):
        a = plain(side, grain=grain, gop=gop, keys=keys)
        if not grain: a[a.index("-crf") + 1] = str(crf)
        a[a.index("-x264-params") + 1] += ":mbtree=0:qcomp=1"
        return a
    return args
