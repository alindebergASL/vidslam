"use client";
import { useEffect, useState } from "react";
import { Fold } from "@/components/sound/Steps";
import { useToast } from "@/components/Toaster";
import { BED_PRESET_STYLES, BackgroundFields } from "@/components/sound/shared";
import { api, errorText, type BedPreset, type SoundStory } from "@/lib/api";

/**
 * A story's background: its @bed cues on or off, a preset bed for an ASMR
 * or sleep story with none, and the music prompt. Saving checks the music
 * prompt with the story; Generate then makes (and prices) the beds and
 * music, and the render mixes them for free.
 */
export function BackgroundPanel({
  story,
  disabled,
  onSaved,
}: {
  story: SoundStory;
  disabled: boolean;
  onSaved: (s: SoundStory) => void;
}) {
  const toast = useToast();
  const stored = () => ({
    beds: story.settings.beds !== false,
    bed_preset: (story.settings.bed_preset ?? "") as BedPreset,
    music_prompt: story.settings.music_prompt ?? "",
  });
  const [value, setValue] = useState(stored);
  const [edited, setEdited] = useState(false);
  const [saving, setSaving] = useState(false);
  useEffect(() => {
    if (!edited) setValue(stored());
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [story.id, story.updated_at]);

  const style = String(story.settings.style || "");
  const save = async () => {
    setSaving(true);
    try {
      const s = await api.updateStory(story.id, {
        settings: {
          ...story.settings,
          beds: value.beds,
          bed_preset: value.beds && BED_PRESET_STYLES.includes(style) ? value.bed_preset : "",
          music_prompt: value.music_prompt.trim(),
        },
      });
      setEdited(false);
      onSaved(s);
      toast.success("Background saved");
    } catch (e) {
      toast.error(errorText(e, "Couldn't save the background"));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Fold title="Background" note={edited ? "not saved yet" : value.music_prompt.trim() ? "with music" : value.beds ? "sounds, no music" : "off"}>
      <BackgroundFields
        style={style}
        beds={value.beds}
        preset={value.bed_preset}
        music={value.music_prompt}
        disabled={disabled}
        onChange={(p) => {
          setEdited(true);
          setValue((v) => ({ ...v, ...p }));
        }}
      />
      <button type="button" className="btn-ghost" disabled={disabled || saving || !edited} onClick={save}>
        {saving ? "Saving…" : "Save background"}
      </button>
    </Fold>
  );
}
