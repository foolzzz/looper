### Internal

- The release gate checks the full `release/X.Y.Z` history, including commits after the tag. It refuses missing release refs and tags on `main`'s first-parent chain when the order of integration cannot be established. A merge that removes a path shared by all its parents requires approval. Approvals must match the complete entry on the main baseline, and named approval and cherry-pick sources must already be reachable there. The check records the blob ID of the manifest it actually reads.
