"""Build a new dictionary directory; see dictionary_build for source attribution."""
from dictionary_build import run,normalise

if __name__ == "__main__":
    import runpy
    runpy.run_module("dictionary_build",run_name="__main__")
