# Content-defined episodes

Projects may define reusable episode collections in `episodes.json` at the project root.
The file is optional; projects without it continue to use capture-day labels.

```json
{
  "version": 1,
  "episodes": [
    {
      "id": "food",
      "name": "Food route",
      "members": ["GX010680.MP4", "GX010681"]
    },
    {
      "id": "paris",
      "name": "Paris city line",
      "members": ["GX010681", "GX010690.MP4"]
    }
  ]
}
```

`id` is a stable artifact scope and accepts letters, numbers, `.`, `_`, and `-` (up to 60 characters).
`name` is the UI label. `members` is a de-duplicated list of source references. A member may occur in any number of episodes.

Resolution starts with the project `videos.json` allowlist, so an episode can be created before compression or AI analysis. The resolver accepts a selected source path, basename, stem, analysis `source_file`/`source_path`, compressed aliases, and `MediaIdentity` aliases. Matching is case-insensitive; source paths are retained when they are available to avoid basename collisions.

The Web UI exposes `GET /api/episodes` and `PUT /api/episodes`. The Run page can create an episode from the current sidebar selection and append another selection to an existing episode. Run preview and execution pass the resolved source files through the existing `files` filter and use the episode ID as the plan/consistency/voiceover scope, producing independent artifacts such as `food_plan.json`.

Capture-day `day_label` remains unchanged for legacy projects and for runs without an `episode_id`. Episode selection and `all_days` are mutually exclusive.
