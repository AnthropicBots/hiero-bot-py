# Hydra Maintainer brand assets

![Serpent logo with the full name, symbol, stacked logo and text alternatives](serpent-brand-kit/Overview.png)

**Serpent** is the current Hydra Maintainer logo. Use the full name when introducing the app and the three-headed symbol for small icons.

[Essential files](serpent-essentials.zip) · [Complete kit](serpent-brand-kit.zip) · [Brand guide](serpent-brand-kit/Brand-guide.pdf) · [File inventory](serpent-brand-kit/inventory.csv)

## Choose an asset

| Use | On light backgrounds | On dark backgrounds |
| --- | --- | --- |
| README or website | [Black logo](serpent-brand-kit/06-github/readme-black.svg) | [White logo](serpent-brand-kit/06-github/readme-white.svg) |
| Square layout | [Black stacked logo](serpent-brand-kit/01-vector/hydra-stacked-black.svg) | [White stacked logo](serpent-brand-kit/01-vector/hydra-stacked-white.svg) |
| GitHub App badge | [Black symbol](serpent-brand-kit/06-github/app-badge-black-200.png) | [White symbol](serpent-brand-kit/06-github/app-badge-white-200.png) |
| Repository social preview | [Light background](serpent-brand-kit/06-github/social-preview-light-1280x640.png) | [Dark background](serpent-brand-kit/06-github/social-preview-dark-1280x640.png) |

For a GitHub App badge, pair the transparent white symbol with a black background (`#000000`). Upload the repository social preview separately in GitHub settings. These settings do not change when the files are merged.

## Use the kit

Extract the complete ZIP and open `index.html` locally to filter by size, format or purpose. The [usage notes](serpent-brand-kit/START-HERE.md) cover platform-specific exports. The [concepts](concepts/) folder preserves earlier design studies.

The README uses a `<picture>` element to switch between light and dark modes. The dashboard serves a small selection of assets directly from this kit. If you change their paths, update `BRAND_ASSETS` in [app/main.py](../app/main.py) and the corresponding entries in [.dockerignore](../.dockerignore) together.
