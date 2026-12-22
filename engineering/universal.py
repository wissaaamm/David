"""Languages supported by the offline Windows controller, independent of legacy plans."""
from pathlib import PurePosixPath

from engineering.sandbox import IMAGES as ALL_IMAGES

LANGUAGES = {
    "cpp": ("C", "C++", "C/C++"), "go": ("Go",), "java": ("Java",),
    "node": ("JavaScript", "TypeScript", "JavaScript/TypeScript"),
    "python": ("Python",), "rust": ("Rust",),
}
IMAGES = {name: ALL_IMAGES[name] for name in LANGUAGES}
EXTENSIONS = {
    "cpp": "c h cpp cc cxx hpp hxx hh", "go": "go", "java": "java",
    "node": "js ts mjs cjs mts cts", "python": "py", "rust": "rs",
}
BY_SUFFIX = {"." + ext: key for key, values in EXTENSIONS.items() for ext in values.split()}
BY_NAME = {language.lower(): key for key, values in LANGUAGES.items() for language in values}


def runtime_for(row):
    runtime = BY_SUFFIX.get(PurePosixPath(row["path"]).suffix)
    return runtime if runtime and row.get("language") in LANGUAGES[runtime] else None


def selected(runtime):
    if runtime == "auto":
        return frozenset(IMAGES)
    if runtime not in IMAGES:
        raise ValueError("Unsupported universal runner environment")
    return frozenset([runtime])
