"""Produce ephemeral synthetic Dutch clips for training. Run in a scratch directory."""

import json
import random
from multiprocessing import Pool
from pathlib import Path

# Optional training packages belong to the separate offline environment in README.md.
import numpy as np  # pyright: ignore[reportMissingImports]
import onnxruntime as ort  # pyright: ignore[reportMissingImports]
from piper_tts import PiperConfig, PiperVoice, SynthesisConfig  # pyright: ignore[reportMissingImports]
from scipy.signal import resample_poly  # pyright: ignore[reportMissingImports]

VOICES = (
    "nl_NL-pim",
    "nl_NL-ronnie",
    "nl_BE-rdh",
    "nl_BE-flemishguy",
    "en_US-libritts_r",
)
START = [
    "Hé Eva",
    "Hey Eva",
    "Hee Eva",
    "Hé, Eva",
    "Hée Eva",
    "Hé Eva",
    "Hey, Eva",
    "Hey Eva",
]
END = [
    "",
    "",
    "",
    "",
    " hoe laat is het",
    " hoe is het ermee",
    " zet het licht aan",
    " zet de lampen uit",
    " heb jij tijd",
    " kan je helpen",
    " wat is er",
    " gaat het",
    " wie is dat",
    " weet jij iets",
    " vertel eens",
    " wil je dat doen",
    " doe de verwarming aan",
    " is er iemand",
    " ik ben thuis",
    " wat eten we",
    " maak een afspraak",
    " open dat",
    " mag ik",
    " waar is mijn tas",
    " speel dit af",
]
NEAR = ["Emma", "Evert", "oma", "even", "Ava", "Edwin", "Vera", "een vraag", "lieve", "Iva", "Lisa", "Evi", "jij", "Freek", "mama", "allemaal", "Erik", "Steven", "Anna", "Elise", "Alex", "Siri", "Google", "Jesse", "Jasper", "pap", "en waar", "daar", "wie is dat", "hoe laat is het", "iedereen", "Henk", "mevrouw", "heeft hij", "welkom", "hoe gaat het", "wie ben jij", "even wachten", "Evaatje", "Eef", "Levi", "Evelien", "en wat"]
FIRST = ["Eva", "Eva is er", "Eva wat is dat", "Even", "Heel even", "Heel eventjes", "Nee Eva", "Nee even", "Geef aan", "Geef me even", "Geef haar", "Geef het maar", "Heeft ze", "Heeft hij", "Even kijken", "Ik ben Eva", "Ze heet Eva", "Die heet Eva", "Ik zei hé Eva", "Hij roept hé Eva", "Zeg eens hé Eva", "Hallo allemaal", "Hey", "Hee", "Hee daar", "Hoe is het ermee", "Hoe laat is het", "Doe de deur dicht", "Dit is gaaf", "Heb je even", "Heel veel", "Zal ik even", "Ik weet het", "We zijn er", "Zet het licht uit", "Kan je", "Uit de weg", "Wat doe jij", "Ik heb", "Weet je", "Ja", "Nee", "Helaas", "De televisie", "Twee vragen", "Zeven", "Zeven uur", "Wie van jullie", "Wij gaan", "Heb je dat", "Veel plezier", "Helemaal", "Een van de", "Hé van wie is dat", "Daar ben ik", "Heel vaak", "Leven", "We zijn thuis", "We hebben een hond", "Vraag het Eva", "Eten", "Geen idee", "Het is hier", "Een ogenblik", "Het regent", "Een vraag", "Ze heeft gelijk", "Hoi Eva", "Hallo Eva", "Ik ga even", "Weet je wat", "Twee weken", "Niet doen", "Waar ben je", "Het gaat goed", "Ben je daar", "Wie is het", "Wacht even", "Vandaag", "Wat zegt ze", "Helemaal niet", "Hé wat", "Morgen", "Wie wil koffie", "Waarom", "Waar is", "Zet de lichten in de woonkamer uit", "Hoe gaat het", "Doe dat", "Waarom dan", "Help mij", "Heb je zin", "Ik kom eraan", "Dat hoeft niet", "Wie heeft", "Kom je eten", "Het is al laat", "Goedemorgen"]
EXTRA = ["Ik ben er", "Hele fijne", "Neem wat", "Hey wat", "Even wachten", "He wat doe je", "Wat eten we", "Wie was dat", "Ben je er", "We hebben", "Het is Eva", "Wie weet waar", "We gaan", "Ik dacht", "Een van je", "Jij bent", "Gaan we eten", "Geven", "We lopen", "We gaan even", "Ik sta hier", "Voor de deur", "Zeg even", "Zei ze", "Het is best warm", "Nog even", "Heel veel", "Geef eens", "Vijf over", "Wat een dag", "Gaan we", "Gelukkig", "Kom op", "Ik vroeg", "Die deur", "De tuin", "Jij ook", "Nieuwe", "Kijk daar", "Hoe kan ik", "Ik was", "Zeg het", "Kom maar", "Laten we", "Doe het", "We zijn", "We kunnen", "Kan ik", "De wereld", "Daar gaan we", "Ik weet waar", "Zij heeft", "Ik ga naar", "Hier is", "Ik heb een idee", "Het lijkt", "Een hele", "Jij ook", "Laten we gaan", "Een nieuwe", "Blijf even", "Heb je een", "Hou op", "Hij vraagt", "Hé even", "Hé waar", "Ga maar", "Hoelang", "Wil jij", "Hele fijne", "Kijk eens", "Geef even", "Best wel", "Is dat", "Laat maar", "Kan je", "Mag ik", "He goed", "Nee dat", "Gaat het", "Heel goed", "Welke", "Niemand", "Even wachten"]
OTHER = FIRST[:70] + EXTRA + FIRST[70:]


def generate(task):
    name, part, index, speaker = task
    rng = random.Random(127 + index * 100 + part)
    stem = f"{name}-medium.onnx"
    config = PiperConfig.from_dict(json.loads(Path(stem + ".json").read_text()))
    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    model = PiperVoice(ort.InferenceSession(stem, sess_options=options), config)

    def synth(phrase, speed):
        cfg = SynthesisConfig(speaker_id=speaker, length_scale=speed)
        wave = np.concatenate(
            [c.audio_float_array for c in model.synthesize(phrase, cfg)]
        )
        return resample_poly(wave, 16000, config.sample_rate).astype("float32")

    if not part and not index:
        pcm = synth("Hé Eva hoe laat is het?", 0.96)
        (np.clip(pcm, -1, 1) * 26000).astype("<i2").tofile("browser.pcm")
    data = {}
    for i in range(60 if name.startswith("en_") else 90):
        label = int(i % 5 < 2)
        if name.startswith("en_"):
            speaker = rng.randrange(904)
            if label:
                start = rng.choice(
                    [
                        "Hey Ava",
                        "Hey, Ava",
                        "Hey Ava",
                        "Hey Ava",
                        "Hey, Ava",
                        "Hey A va",
                    ]
                )
            elif i % 5 == 2:
                start = "Hey " + rng.choice(
                    ["Emma", "Eve", "Eva", "even", "Everett", "there", "you", "Evan", "haven", "Ella", "how", "Amy", "Lisa", "Adam", "Ellen", "Ed", "even if", "look", "Alexa", "Evelyn", "Abby", "over", "hey", "Siri", "people", "Mabel", "again", "we have", "Liam", "he was", "Anna", "Kayla", "Apple", "over there", "Avon", "Taylor", "Vera"]
                )
            else:
                start = rng.choice(
                    ["what", "save it", "hey", "believe me", "hi", "over there", "where is", "how come", "every", "I am", "never", "later", "thank you", "are you", "I have", "can you", "that was", "we know", "available", "hey", "even", "it is", "hey now", "hey", "here", "Ava", "Eva", "hello Ava", "gave up", "say Ava", "how can", "in a moment", "they have", "I said hey Ava", "go ahead", "they were", "why", "she", "her name is", "hey wait", "turn it", "we have", "see you", "baby", "okay"]
                )
            text = (
                start
                + rng.choice(
                    [
                        "",
                        "",
                        " turn on",
                        " it is time",
                        " how are you",
                        " what time",
                        " can you",
                        " are you",
                        " where is",
                        " who",
                        " do you know",
                    ]
                )
                + rng.choice([".", "?"])
            )
            data[f"{label}_{i}"] = synth(text, rng.uniform(0.78, 1.14))[:30000]
            continue
        if label:
            start = rng.choice(START)
        elif i % 5 == 2:
            start = rng.choice(START).replace("Eva", rng.choice(NEAR))
        else:
            choices = OTHER if index == 3 or part >= 4 else FIRST
            start = rng.choice(choices)
        text = (
            start + rng.choice(["", "", ","]) + rng.choice(END) + rng.choice([".", "?"])
        )
        data[f"{label}_{i}"] = synth(text, rng.uniform(0.78, 1.17))[:32000]
    np.savez(f"clips/{index:02d}-{part}.npz", **data)
    return index, part


if __name__ == "__main__":
    Path("clips").mkdir()
    jobs = [
        (name, part, index, 0)
        for index, name in enumerate(VOICES)
        for part in range(28 if index == 4 else 7)
    ]

    with Pool(6) as pool:
        for result in pool.imap_unordered(generate, jobs):
            print(result, flush=True)
