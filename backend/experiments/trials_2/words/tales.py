"""The made-up story the tests read (written for this trial)."""
PARTS = [
 ("Chapter 1: The cabin by the lake", """The lake was so still that night, it held every star.
On the far shore, where the reeds grow tall, somebody had left a lamp in the window of the old cabin, and its light lay on the water like a long, slow road.
Mara let the boat drift. She had rowed all afternoon, and her arms were pleasantly tired; the oars dripped, one drop at a time, and each drop drew a ring that widened until it touched the dark.
There was no wind, no voice, no engine anywhere. Only the small sounds were left: a fish turning over, the rope creaking, her own breath going in and out.
She thought of the letter in her pocket, and then she decided not to think of it until morning.
The hills had put their edges away. The sky came down, closer and closer, until she could not have said where the one ended and the other began.
When the boat touched the landing it made hardly any noise at all.
She tied it with the knot her grandfather had taught her, twice around and once under, and she walked up the path with her shoes in her hand, because the grass was cool and because nobody was there to mind.
The door was not locked. It never had been."""),
 ("Chapter 2: A single candle", """Inside it smelled of wax and apples and old rope.
She lit one candle and set it by the window, beside the other lamp, so that the two lights kept each other company.
The rain came after that, softly at first, a few fingers on the roof, and then a whole quiet crowd of them.
She put the kettle on. She took down the blue cup, the one with the chip, and wrapped the blanket round her shoulders, and sat where she could see the flame.
It leaned when the draught came, and stood up again, and leaned, and stood, as if it were listening to somebody tell it a very long story.
Outside, the lake took in the rain without complaint. Every drop was given a ring, and every ring was given all the time it wanted.
Nothing needed to be finished tonight. Nothing needed to be found.
After a while she noticed that the cup was empty, and that she could not remember drinking it, and this seemed to her exactly as it should be."""),
 ("Chapter 3: The lantern path", """When the rain had gone by, the trees went on dripping, and she took the lantern down from its nail.
The path behind the cabin knew the way, and she let it lead. Between the trunks the mist stood waist high, pale as milk, and it parted for her and closed again behind.
An owl asked its one question. Far off, another answered.
She walked without counting the steps, past the stone wall, past the place where the foxes live, and down to the little bridge, where the stream says the same kind word over and over to anyone who stops.
She stopped. She stood there for as long as it takes to forget the time.
Then she turned the lantern low, and lower, until the dark was no longer something outside the light, but only a wide, soft room with the lamp put out."""),
]
CAST = "@cast NARRATOR [center]: warm adult voice, close to the mic\n@cast MARA [left]: adult woman, low voice\n"


def script() -> str:
    """One paragraph a line, as the app's writer does: lines of one speaker merge into clips of up to 1800 characters."""
    out = CAST
    for t, body in PARTS:
        out += f"\n# {t}\n@bed ambience \"still water at night\"\n" + body + "\n"
    return out
