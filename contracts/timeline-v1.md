# Single-run timeline

The `show` operation takes one validated bundle and the `timeline-v1` profile.
The worker renders the same timeline as `tracewake show --out` using the bundle's
recorded events and blobs. Both the compact CLI view and HTML report use
recorded sequence order. File diffs use a preceding recorded read or write of the same
path and identify the source step. If the previous contents are unknown the
report labels them as unknown and shows the new content.

The `timeline_json` envelope carries the event count, provenance, and the
exact identity of the standalone `timeline_html` companion. The HTML escapes
recorded text and uses no external resources.
