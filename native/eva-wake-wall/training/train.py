"""Train the small wall classifier offline, in the same scratch directory as synthesize.py."""

import random
from multiprocessing import Pool
from pathlib import Path

# Optional training packages belong to the separate offline environment in README.md.
import numpy as np  # pyright: ignore[reportMissingImports]
from scipy import fft, signal  # pyright: ignore[reportMissingImports]


def filters():
    hz = np.arange(257) * 16000 / 512
    edges = 700 * np.expm1(np.linspace(np.log1p(80 / 700), np.log1p(7600 / 700), 26))
    bands = []
    for lo, mid, hi in zip(edges, edges[1:], edges[2:]):
        bands.append(
            np.maximum(0, np.minimum((hz - lo) / (mid - lo), (hi - hz) / (hi - mid)))
        )
    return np.array(bands, dtype=np.float32).T.copy()


MEL = filters()
WINDOW = np.hanning(400).astype("float32")
N = 320 * 63 + 400


def augment(task):
    seed, source = task
    english = source.name.startswith("04-")
    first_batch = int(source.name[:2]) < 3 and int(source.stem[3:]) < 4
    if first_batch:
        seed = int(source.name[:2]) * 4 + int(source.stem[3:])
    rng = np.random.default_rng(seed)
    rows = []
    labels = []
    with np.load(source) as samples:
        for key in samples:
            a = samples[key]
            energy = np.mean(a[: len(a) // 320 * 320].reshape(-1, 320) ** 2, axis=1)
            onset = np.argmax(energy > energy.max() * 0.004) * 320
            a = a[onset:]
            a /= max(0.001, abs(a).max())
            for _ in range(11 if english else 18):
                lead = rng.integers(-450, 2250)
                speed = (
                    rng.uniform(0.86, 1.16) if first_batch else rng.uniform(0.84, 1.22)
                )
                x = np.interp(
                    (np.arange(N) - lead) * speed, np.arange(len(a)), a, left=0, right=0
                )
                # Synthetic room reflections, microphone colour and unrelated background.
                dry = x.copy()
                for _ in range(rng.integers(1, 7)):
                    delay = rng.integers(45, 2450)
                    x[delay:] += (
                        dry[:-delay] * rng.uniform(-0.48, 0.48) * np.exp(-delay / 1500)
                    )
                x = np.asarray(
                    signal.lfilter(
                        [1, rng.uniform(-0.75, 0.65)], [1, rng.uniform(-0.7, 0.3)], x
                    )
                )
                x *= 0.15 / max(0.001, np.std(x))
                if rng.random() < 0.28:
                    x = np.clip(x, -0.35, 0.35)
                noise = np.asarray(
                    signal.lfilter(
                        [1], [1, -rng.uniform(0.1, 0.98)], rng.standard_normal(N)
                    )
                )
                x += noise * (10 ** rng.uniform(-3.7, -1.23) / np.std(noise))
                # Early look while the speaker continues, or the complete wake.
                if rng.random() < 0.42:
                    x[rng.integers(15040, 18560) :] = 0
                rows.append(x.astype("float32"))
                labels.append(int(key[0]))
    feats = []
    for k in range(0, len(rows), 80):
        w = (
            np.lib.stride_tricks.sliding_window_view(
                np.stack(rows[k : k + 80]), 400, axis=1
            )[:, ::320]
            * WINDOW
        )
        lm = np.log(np.maximum(1e-10, (abs(np.asarray(fft.rfft(w, n=512))) ** 2) @ MEL))
        f = np.maximum(-2, (lm - lm.max(axis=(1, 2), keepdims=True)) / 5 + 1)
        feats.append(f.transpose(0, 2, 1))
    np.savez(
        "features/" + source.name,
        x=np.concatenate(feats),
        y=np.array(labels, dtype=np.float32),
    )
    return source.name


def train():
    import torch  # pyright: ignore[reportMissingImports]
    from torch import nn  # pyright: ignore[reportMissingImports]

    torch.set_num_threads(4)
    torch.manual_seed(97)
    rng = random.Random(138)
    paths = sorted(Path("features").glob("*.npz"))

    def load(validation):
        data = [
            np.load(p)
            for p in paths
            if (p.name.endswith("-3.npz") or p.name in ("04-12.npz", "04-25.npz"))
            == validation
        ]
        return [
            torch.from_numpy(np.concatenate([d[k] for d in data])).contiguous()
            for k in ("x", "y")
        ]

    x, y = load(False)
    vx, vy = load(True)
    print("train", x.shape, "validation", vx.shape, flush=True)
    layers = []
    c = 24
    for channels, width in ((32, 5), (48, 5), (48, 3), (48, 3)):
        layers += [
            nn.Conv1d(c, channels, width, padding=width // 2, bias=False),
            nn.BatchNorm1d(channels),
            nn.ReLU(),
            nn.MaxPool1d(2),
        ]
        c = channels
    model = nn.Sequential(*layers, nn.Flatten(), nn.Dropout(0.3), nn.Linear(48 * 4, 1))
    opt = torch.optim.AdamW(model.parameters(), lr=0.002)
    epochs = 23
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(opt, epochs)
    best = 1e5
    for epoch in range(epochs):
        model.train()
        for indices in torch.randperm(len(x)).split(192):
            b = x[indices]
            band = rng.randint(0, 21)
            b[:, band : band + rng.randint(0, 3)] = 0
            t = rng.randint(0, 58)
            b[:, :, t : t + rng.randint(0, 6)] = 0
            b += torch.randn(len(b), 24, 1) * 0.115
            if rng.random() < 0.7:
                b = b.clamp(min=rng.uniform(-1.72, -0.9))
            if rng.random() < 0.5:
                b[: len(b) // 3] = torch.roll(b[: len(b) // 3], rng.choice([-1, 1]), 1)
            output = model(b).flatten()
            loss = nn.functional.binary_cross_entropy_with_logits(output, y[indices])
            opt.zero_grad()
            loss.backward()
            opt.step()
        scheduler.step()
        model.eval()
        with torch.no_grad():
            pred = model(vx).flatten()
            score = nn.functional.binary_cross_entropy_with_logits(pred, vy).item()
            stats = [
                (
                    t,
                    int(((pred < t) & (vy == 1)).sum()),
                    int(((pred >= t) & (vy == 0)).sum()),
                )
                for t in (0, 2, 4, 6)
            ]
            print(epoch, round(score, 4), stats, flush=True)
            if epoch >= 6 and score < best:
                best = score
                pars = []
                for i in (0, 4, 8, 12):
                    layer, norm = model[i], model[i + 1]
                    assert isinstance(layer, nn.Conv1d) and isinstance(
                        norm, nn.BatchNorm1d
                    )
                    conv = torch.nn.utils.fusion.fuse_conv_bn_eval(layer, norm)
                    assert conv.bias is not None
                    pars.extend([conv.weight.numpy(), conv.bias.numpy()])
                output_layer = model[-1]
                assert (
                    isinstance(output_layer, nn.Linear)
                    and output_layer.bias is not None
                )
                pars.extend([output_layer.weight.numpy(), output_layer.bias.numpy()])
                packed = np.concatenate([p.ravel() for p in pars])
                assert len(packed) == 25713 and np.all(np.isfinite(packed))
                packed.astype("<f4").tofile("eva-wake-local.bin")


if __name__ == "__main__":
    Path("features").mkdir()
    files = sorted(Path("clips").glob("*.npz"))
    assert len(files) == 56
    with Pool(4) as pool:
        for p in pool.imap_unordered(augment, enumerate(files)):
            print(p, flush=True)
    train()
