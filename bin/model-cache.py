#!/usr/bin/env python3
"""Manage the optional faster-whisper model disk caches on demand."""
import argparse
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from model_profiles import cache_path_for, directory_size, hub_cache_root, profiles_for


def status(selection):
    root = hub_cache_root()
    for profile in profiles_for(selection):
        path = cache_path_for(profile, root)
        size = directory_size(path) if path.exists() else 0
        print(f"{profile.key:8} {profile.model_id:20} {'cached' if path.exists() else 'not cached'} {size / 1024**3:.2f} GiB")


def download(selection, device, compute_type):
    from faster_whisper import WhisperModel
    for profile in profiles_for(selection):
        print(f"Downloading/loading {profile.label} ({profile.model_id})…", flush=True)
        WhisperModel(profile.model_id, device=device, compute_type=compute_type)
        print(f"Ready: {profile.model_id}")


def remove_with_hub(repo_id, root):
    """Have huggingface_hub delete a cached model; True when it did.

    Newer versions of the library keep the large files in a store shared by all
    models (hub/blobs), with only links in the model's own folder. Deleting that
    folder alone would report success and free almost nothing.
    """
    try:
        from huggingface_hub import scan_cache_dir
        info = scan_cache_dir(root)
        repo = next((entry for entry in info.repos
                     if entry.repo_id == repo_id and entry.repo_type == "model"), None)
        if repo is None:
            return False
        info.delete_revisions(*[revision.commit_hash for revision in repo.revisions]).execute()
        return True
    except Exception as exc:  # an old or missing library: fall back to the folder
        print(f"(huggingface_hub could not remove it itself: {exc})")
        return False


def remove(selection):
    root = hub_cache_root()
    for profile in profiles_for(selection):
        path = cache_path_for(profile, root)
        if path.exists():
            remove_with_hub(profile.cache_repo, root)
            if path.exists():
                shutil.rmtree(path)
            print(f"Removed {path}")
        else:
            print(f"Not cached: {profile.model_id}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "download", "remove"))
    parser.add_argument("profile", choices=("fast", "turbo", "accurate", "both", "all"), nargs="?",
                        default="all", help="both is fast and accurate; all adds turbo")
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--compute-type", default="int8")
    args = parser.parse_args()
    if args.action == "status":
        status(args.profile)
    elif args.action == "download":
        download(args.profile, args.device, args.compute_type)
    else:
        remove(args.profile)


if __name__ == "__main__":
    main()
