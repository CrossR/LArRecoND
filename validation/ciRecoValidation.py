"""Summarise a LArRecoND CI output file and compare it with reference outputs.

PandoraOuterface output is used when available, as it holds everything the
PandoraInterface output is needed for here, plus the track/shower fits and PID.
Otherwise the PandoraInterface output is used.

Writes <dataset-id>.json (containing the markdown for the PR comment),
<dataset-id>.png and, if timings are given, <dataset-id>-perf.json.
"""

import argparse
import json
import sys
from pathlib import Path

import awkward as ak
import matplotlib
import numpy as np
import uproot

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

# A true particle is considered if it has at least this many hits (summed over
# the 2D views), and is well reconstructed if the PFO holding most of it has
# completeness and purity above these cuts.
MIN_TRUE_HITS = 50
MIN_COMPLETENESS = 0.5
MIN_PURITY = 0.5
# PFOs smaller than this are not counted as pieces of a true particle.
MIN_PIECE_HITS = 10

PARTICLE_TYPES = (
    ("muons", (13,)),
    ("protons", (2212,)),
    ("charged pions", (211,)),
    ("electrons / photons", (11, 22)),
)

# Traffic lights: changes smaller than UNCHANGED are not marked, and a change
# for the worse is red once it is larger than LARGE.
UNCHANGED = 0.005
LARGE = 0.05

# Run time and memory vary between CI machines, so only larger relative changes
# are marked, and tiny absolute ones are ignored.
PERF_UNCHANGED = 0.10
PERF_LARGE = 0.20
PERF_MIN_CHANGE = {"time": 30, "per_event": 5, "memory": 100}  # seconds, seconds, MB

EVENT_BRANCHES = ("run", "subRun", "event", "unixTime", "startTime")
PFO_BRANCHES = (
    "sliceId", "n3DHits", "isShower", "isClearRockOrCosmic", "trackScore",
    "gotMatch", "mcId", "mcNuId", "mcPDG", "nSharedHits", "completeness", "purity",
)
FIT_BRANCHES = ("trkfitLength", "trkfitContained", "trkfitPID_PDG", "shwrEnergy")

CURRENT_COLOUR = "#d06b3c"
REFERENCE_COLOURS = ("#2878a5", "#4c9a5a", "#8e6bb0")
REFERENCE_STYLES = ("-", "--", ":")


def read_file(path, source):
    """Read one output file into flat per-PFO arrays."""
    with uproot.open(path) as root_file:
        tree = root_file["LArRecoND"]
        wanted = EVENT_BRANCHES + PFO_BRANCHES
        if source == "Outerface":
            wanted += FIT_BRANCHES
        missing = sorted(set(wanted) - set(tree.keys()))
        if missing:
            raise ValueError(f"Missing branches in {path}: {', '.join(missing)}")
        data = tree.arrays(list(wanted))

    entries = len(data)
    per_event = ak.to_numpy(ak.num(data["n3DHits"]))
    run = {
        name: ak.to_numpy(ak.flatten(data[name]))
        for name in wanted
        if name not in EVENT_BRANCHES
    }
    events = list(zip(*(ak.to_numpy(data[name]).tolist() for name in EVENT_BRANCHES)))
    run["eventKey"] = [key for key, n in zip(events, per_event) for _ in range(n)]
    run["entries"] = entries
    run["source"] = source
    return run


def load(interface_path, outerface_path):
    """Load the Outerface output if usable, else the Interface output."""
    for path, source in ((outerface_path, "Outerface"), (interface_path, "Interface")):
        if path is None or not Path(path).is_file() or Path(path).stat().st_size == 0:
            continue
        try:
            return read_file(path, source)
        except Exception as error:
            print(f"Could not use {source} file {path}: {error}", file=sys.stderr)
    return None


def particle_key(run, i):
    return (run["eventKey"][i], int(run["mcNuId"][i]), int(run["mcId"][i]))


def find_true_particles(runs):
    """{key: |PDG|} of the true particles matched by any of the runs.

    The files only list true particles that some PFO matched, so the union is
    used, so that a particle lost by one run still counts against it.
    """
    particles = {}
    for run in runs:
        for i in np.flatnonzero((run["gotMatch"] == 1) & (run["completeness"] > 0)):
            if run["nSharedHits"][i] / run["completeness"][i] >= MIN_TRUE_HITS - 0.5:
                particles[particle_key(run, i)] = abs(int(run["mcPDG"][i]))
    return particles


def median(values):
    return float(np.median(values)) if len(values) else None


def measure(run, particles):
    """All the numbers for one run, plus the arrays used for plotting."""
    best, pieces = {}, {}
    for i in np.flatnonzero(run["gotMatch"] == 1):
        key = particle_key(run, i)
        if key not in best or run["completeness"][i] > best[key][0]:
            best[key] = (run["completeness"][i], run["purity"][i])
        if run["purity"][i] > MIN_PURITY and run["n3DHits"][i] >= MIN_PIECE_HITS:
            pieces[key] = pieces.get(key, 0) + 1

    completeness = np.array([best.get(key, (0, 0))[0] for key in particles])
    purity = np.array([best.get(key, (0, 0))[1] for key in particles])
    n_pieces = np.array([pieces.get(key, 0) for key in particles])
    good = (completeness > MIN_COMPLETENESS) & (purity > MIN_PURITY)
    pdgs = np.array(list(particles.values()))

    hits = run["n3DHits"]
    scored = run["trackScore"] >= 0
    track = run["isShower"] == 0

    values = {
        "good": (int(good.sum()), len(particles)),
        "pieces": float(n_pieces.mean()) if len(particles) else None,
        "completeness": float(np.average(run["completeness"], weights=hits)),
        "purity": float(np.average(run["purity"], weights=hits)),
        "slices": len(set(zip(run["eventKey"], run["sliceId"].tolist()))),
        "pfos": len(hits),
        "tracks": int(track.sum()),
        "showers": int((~track & scored).sum()),
        "unclassified": int((~track & ~scored).sum()),
        "rock": int((run["isClearRockOrCosmic"] == 1).sum()),
    }
    for name, codes in PARTICLE_TYPES:
        mask = np.isin(pdgs, codes)
        values[name] = (int(good[mask].sum()), int(mask.sum()))

    arrays = {
        "completeness": completeness,
        "purity": purity,
        "pieces": n_pieces,
        "hits": hits,
    }

    if run["source"] == "Outerface":
        length = run["trkfitLength"][track]
        energy = run["shwrEnergy"][~track & scored]
        arrays["length"] = length[length > 0]
        arrays["energy"] = energy[energy > 0]
        values["length"] = median(arrays["length"])
        values["contained"] = int(run["trkfitContained"][track].sum())
        values["energy"] = median(arrays["energy"])

        # PID, for PFOs which are a good match to a true muon or proton.
        pid = np.abs(run["trkfitPID_PDG"])
        matched = (
            (run["gotMatch"] == 1)
            & (run["completeness"] > MIN_COMPLETENESS)
            & (run["purity"] > MIN_PURITY)
            & (pid != 0)
        )
        for key, code in (("pid_muon", 13), ("pid_proton", 2212)):
            mask = matched & (np.abs(run["mcPDG"]) == code)
            if mask.any():
                values[key] = (int((pid[mask] == code).sum()), int(mask.sum()))

    return values, arrays


# (label, key, kind). The kind sets the formatting and whether a change is
# marked: "good" (n / total, higher is better), "lower" (lower is better),
# "higher" (higher is better) or "count"/"number" (neither).
SECTIONS = (
    ("Physics", (
        ("Well-reconstructed particles", "good", "good"),
        *((f"↳ {name}", name, "good") for name, _ in PARTICLE_TYPES),
        ("PFOs per true particle", "pieces", "lower"),
        ("Completeness (hit-weighted)", "completeness", "higher"),
        ("Purity (hit-weighted)", "purity", "higher"),
    )),
    ("Output", (
        ("Slices with a PFO", "slices", "count"),
        ("PFOs", "pfos", "count"),
        ("Tracks", "tracks", "count"),
        ("Showers", "showers", "count"),
        ("Not classified", "unclassified", "count"),
        ("Tagged as rock or cosmic", "rock", "count"),
    )),
    ("Fits and PID (Outerface)", (
        ("Median track length [cm]", "length", "number"),
        ("Contained tracks", "contained", "count"),
        ("Median shower energy", "energy", "number"),
        ("Muons identified as muons", "pid_muon", "good"),
        ("Protons identified as protons", "pid_proton", "good"),
    )),
)


def show(value, kind):
    if value is None:
        return "–"
    if kind == "good":
        return f"{value[0]:,} / {value[1]:,}"
    if kind == "count":
        return f"{value:,}"
    if kind == "number":
        return f"{value:,.1f}"
    return f"{value:.2f}"


def signed(value, spec):
    text = format(abs(value), spec)
    if float(text.replace(",", "")) == 0:
        return "0"
    return ("+" if value > 0 else "−") + text


def change(current, reference, kind):
    """The change from the reference, with a traffic light where meaningful."""
    if current is None or reference is None:
        return "–"

    if kind == "count":
        return signed(current - reference, ",")
    if kind == "number":
        return signed(current - reference, ",.1f")

    if kind == "good":
        if not current[1] or not reference[1]:
            return "–"
        better = current[0] / current[1] - reference[0] / reference[1]
        same_total = current[1] == reference[1]
        if same_total:
            text = signed(current[0] - reference[0], ",")
        else:
            text = signed(100 * better, ".1f") + ("" if abs(better) < 0.0005 else " pts")
    else:
        difference = current - reference
        text = signed(difference, ".2f")
        better = difference
        if kind == "lower":
            better = -difference / reference if reference else -difference

    if abs(better) < UNCHANGED:
        return text
    if better > 0:
        return f"🟢 {text}"
    # A single particle is never more than a warning, however small the sample.
    one_particle = kind == "good" and abs(current[0] - reference[0]) <= 1
    return f"🟡 {text}" if -better <= LARGE or one_particle else f"🔴 {text}"


def make_markdown(current, references, source, entries):
    """Tables of the current values against each reference."""
    # References with identical results share a column.
    columns = []
    for name, values in references.items():
        for column in columns:
            if column[1] == values:
                column[0].append(name)
                break
        else:
            columns.append(([name], values))

    tables = []
    for title, rows in SECTIONS:
        rows = [row for row in rows if row[1] in current]
        if not rows:
            continue
        header = f"| {title} | This run |"
        divider = "| --- | ---: |"
        for names, _ in columns:
            header += f" {' = '.join(names)} | Change |"
            divider += " ---: | ---: |"
        lines = [header, divider]
        for label, key, kind in rows:
            line = f"| {label} | {show(current[key], kind)} |"
            for _, values in columns:
                reference = values.get(key)
                line += f" {show(reference, kind)} | {change(current[key], reference, kind)} |"
            lines.append(line)
        tables.append("\n".join(lines))

    note = f"{entries} event{'s' if entries != 1 else ''}, from {source} output."
    if source != "Outerface":
        note += " Outerface output was not available, so there are no fit or PID results."
    body = "\n\n".join(tables)

    if not columns:
        return f"{note} No reference to compare with.\n\n{body}"
    if all(values == current for _, values in columns):
        names = ", ".join(references)
        return (
            f"{note}\n\n**No change** vs {names}.\n\n"
            f"<details><summary>Show values</summary>\n\n{body}\n\n</details>"
        )
    return f"{note}\n\n{body}"


def read_timing(path):
    """Run time and peak memory from the output of GNU `time -v`."""
    fields = {}
    for line in Path(path).read_text().splitlines():
        key, _, value = line.strip().rpartition(": ")
        fields[key] = value
    seconds = 0.0
    for part in fields["Elapsed (wall clock) time (h:mm:ss or m:ss)"].split(":"):
        seconds = 60 * seconds + float(part)
    return {
        "time": seconds,
        "memory": int(fields["Maximum resident set size (kbytes)"]) / 1024,
    }


def show_perf(value, kind):
    if value is None:
        return "–"
    if kind == "memory":
        return f"{value:,.0f} MB"
    if value < 10:
        return f"{value:.1f}s"
    minutes, seconds = divmod(round(value), 60)
    return f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"


def change_perf(current, reference, kind):
    if current is None or not reference:
        return "–"
    relative = (current - reference) / reference
    text = signed(100 * relative, ".0f")
    text += "" if text == "0" else "%"
    if abs(relative) < PERF_UNCHANGED or abs(current - reference) < PERF_MIN_CHANGE[kind]:
        return text
    if relative < 0:
        return f"🟢 {text}"
    return f"🟡 {text}" if relative <= PERF_LARGE else f"🔴 {text}"


def make_perf_markdown(current, references):
    """Table of run time and memory use for each program."""
    header = "| Performance | This run |"
    divider = "| --- | ---: |"
    for name in references:
        header += f" {name} | Change |"
        divider += " ---: | ---: |"
    lines = [header, divider]
    for program, measured in current.items():
        for label, kind in (
            ("run time", "time"),
            ("time per event", "per_event"),
            ("peak RAM", "memory"),
        ):
            if kind not in measured:
                continue
            line = f"| {program} {label} | {show_perf(measured[kind], kind)} |"
            for reference in references.values():
                value = reference.get(program, {}).get(kind)
                line += f" {show_perf(value, kind)} | {change_perf(measured[kind], value, kind)} |"
            lines.append(line)
    return "\n".join(lines)


def chi2_ndf(counts, ref_counts):
    """Shape-only chi-squared per degree of freedom between two histograms."""
    used = (counts + ref_counts) > 0
    if used.sum() < 2 or not counts.sum() or not ref_counts.sum():
        return None
    scale = np.sqrt(ref_counts.sum() / counts.sum())
    difference = scale * counts[used] - ref_counts[used] / scale
    return float(np.sum(difference**2 / (counts[used] + ref_counts[used])) / (used.sum() - 1))


def make_plots(path, title, current, references):
    """Overlay the current distributions on each reference."""
    panels = [
        ("completeness", "Completeness of best match", "True particles", np.linspace(0, 1, 21)),
        ("purity", "Purity of best match", "True particles", np.linspace(0, 1, 21)),
        ("pieces", "PFOs per true particle", "True particles", np.arange(0, 17) - 0.5),
        ("hits", "3D hits per PFO", "PFOs", None),
    ]
    if "length" in current:
        panels += [
            ("length", "Fitted track length [cm]", "Tracks", None),
            ("energy", "Fitted shower energy", "Showers", None),
        ]

    n_rows = (len(panels) + 1) // 2
    figure, axes = plt.subplots(n_rows, 2, figsize=(12, 3.6 * n_rows), constrained_layout=True)
    for axis, (key, label, ylabel, bins) in zip(axes.flat, panels):
        series = [("This run", current[key], CURRENT_COLOUR, "-", 2.0)]
        for index, (name, arrays) in enumerate(references.items()):
            if key in arrays:
                series.append((
                    name, arrays[key], REFERENCE_COLOURS[index % 3],
                    REFERENCE_STYLES[index % 3], 1.4,
                ))

        log_x = bins is None
        if log_x:
            pooled = np.concatenate([values for _, values, *_ in series])
            pooled = pooled[pooled > 0]
            low, high = (pooled.min(), pooled.max()) if pooled.size else (1, 10)
            bins = np.geomspace(low, max(high, low * 10), 31)

        # References first, so this run is drawn on top. Later references are
        # dashed or dotted, so one matching an earlier one stays visible.
        histograms = [
            np.histogram(np.clip(values, bins[0], bins[-1]), bins=bins)[0]
            for _, values, *_ in series
        ]
        for index in [*range(1, len(series)), 0]:
            name, _, colour, style, width = series[index]
            if index:
                score = chi2_ndf(histograms[0], histograms[index])
                if score is not None:
                    name += f"  ($\\chi^2$/ndf {score:.2f})"
            axis.stairs(
                histograms[index], bins, label=name, color=colour,
                linestyle=style, linewidth=width,
            )

        if log_x:
            axis.set_xscale("log")
        axis.set_xlabel(label + (" (last bin includes overflow)" if key == "pieces" else ""))
        axis.set_ylabel(ylabel)
        axis.grid(alpha=0.25)
        axis.legend(fontsize=8)

    figure.suptitle(title, fontsize=14)
    figure.savefig(path, dpi=150)
    plt.close(figure)


def parse_reference(spec):
    """Split "name=path" (or a bare path, named after its file stem)."""
    if "=" in spec:
        name, path = spec.split("=", 1)
        return name.strip(), path.strip()
    return Path(spec).stem, spec


def outerface_next_to(interface_path):
    """The Outerface file saved alongside an Interface file in a CI artifact."""
    suffix = "-LArRecoND.root"
    if not interface_path.endswith(suffix):
        return None
    return interface_path[: -len(suffix)] + "-Outerface.root"


def perf_next_to(interface_path):
    """The performance numbers saved alongside an Interface file, if any."""
    suffix = "-LArRecoND.root"
    path = Path(interface_path[: -len(suffix)] + "-perf.json")
    if not interface_path.endswith(suffix) or not path.is_file():
        return {}
    return json.loads(path.read_text())


def validate(args):
    if not Path(args.input).is_file() or Path(args.input).stat().st_size == 0:
        raise ValueError(f"Output file is missing or empty: {args.input}")

    run = load(args.input, args.outerface)
    if run is None:
        raise ValueError(f"No usable output file: {args.input}")
    if run["entries"] == 0:
        raise ValueError("Output tree has no entries")
    if len(run["n3DHits"]) == 0:
        raise ValueError("Output tree has entries but no reconstructed PFOs")

    reference_runs, reference_perf = {}, {}
    for spec in args.reference:
        name, path = parse_reference(spec)
        reference = load(path, outerface_next_to(path))
        if reference is not None and len(reference["n3DHits"]):
            reference_runs[name] = reference
            reference_perf[name] = perf_next_to(path)

    particles = find_true_particles([run, *reference_runs.values()])
    values, arrays = measure(run, particles)
    references = {name: measure(ref, particles) for name, ref in reference_runs.items()}

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    plot_path = output_dir / f"{args.dataset_id}.png"
    make_plots(
        plot_path,
        f"{args.dataset_name} ({run['source']} output, events: {run['entries']})",
        arrays,
        {name: ref[1] for name, ref in references.items()},
    )

    markdown = make_markdown(
        values,
        {name: ref[0] for name, ref in references.items()},
        run["source"],
        run["entries"],
    )

    perf = {}
    for spec in args.timing:
        program, path = parse_reference(spec)
        if Path(path).is_file():
            try:
                perf[program] = read_timing(path)
            except (KeyError, ValueError) as error:
                print(f"Could not read timing file {path}: {error}", file=sys.stderr)
    # An average, so it includes the start-up time (e.g. loading the geometry).
    if "Interface" in perf:
        perf["Interface"]["per_event"] = perf["Interface"]["time"] / run["entries"]
    if perf:
        perf_path = output_dir / f"{args.dataset_id}-perf.json"
        perf_path.write_text(json.dumps(perf, indent=2) + "\n", encoding="utf-8")
        markdown += "\n\n" + make_perf_markdown(perf, reference_perf)

    summary = {
        "dataset_id": args.dataset_id,
        "dataset_name": args.dataset_name,
        "source": run["source"],
        "entries": run["entries"],
        "values": values,
        "references": {name: ref[0] for name, ref in references.items()},
        "markdown": markdown,
        "plot": plot_path.name,
    }
    summary_path = output_dir / f"{args.dataset_id}.json"
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(markdown)


def main():
    parser = argparse.ArgumentParser(description="Validate and summarise LArRecoND output.")
    parser.add_argument("--input", required=True, help="PandoraInterface output file")
    parser.add_argument("--outerface", help="PandoraOuterface output file, used if present")
    parser.add_argument("--dataset-id", required=True, help="Stable dataset identifier")
    parser.add_argument("--dataset-name", required=True, help="Human-readable dataset name")
    parser.add_argument("--output-dir", required=True, help="Directory for the summary and plot")
    parser.add_argument(
        "--reference",
        action="append",
        default=[],
        metavar="[NAME=]PATH",
        help="Interface output to compare against, e.g. main=x-LArRecoND.root. An "
        "x-Outerface.root next to it is used if present. May be repeated.",
    )
    parser.add_argument(
        "--timing",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="Output of GNU `time -v` for a program. Missing files are skipped.",
    )
    args = parser.parse_args()

    try:
        validate(args)
    except Exception as error:
        print(f"CI validation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
