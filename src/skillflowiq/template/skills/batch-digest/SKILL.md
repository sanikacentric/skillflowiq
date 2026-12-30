---
name: batch-digest
description: Hashes a whole directory as a long-running background batch job and records the combined digest. Use for slow batch processing, bulk checksums and archive fingerprints.
license: Apache-2.0
metadata:
  version: "1.0.0"
---

# Batch digest

1. `listing`: list the files in the directory.
2. `batch`: hash them all. This can take minutes, so run it as a background task.
3. `publish`: publish the combined digest once.

The number of files hashed must equal the number of files listed.
