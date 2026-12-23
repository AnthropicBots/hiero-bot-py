# Hydra Maintainer
## Serpent identity

Open index.html in your browser after extracting the complete kit. Search by use, color, file extension or pixel width. The essentials download contains a smaller selection. The brand guide covers layout and spacing.

Use the primary logo for the first appearance of the name. Use the symbol for the bot or app. Compact and hydra are short-name alternatives. Black and white in a filename describe the artwork. In social graphics, light and dark describe the background.

## GitHub

* [App badge](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/creating-a-custom-badge-for-your-github-app) — Upload app-badge-white-200.png with a black badge background (#000000). The image is transparent. Use the black mark on white for the inverse.
* [Marketplace](https://docs.github.com/en/apps/github-marketplace/listing-an-app-on-github-marketplace/writing-a-listing-description-for-your-app) — Use marketplace-logo-white-512.png on black and marketplace-background-dark-965x482.png with white listing text. The background leaves room for the name GitHub adds.
* [Repository preview](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/customizing-your-repositorys-social-media-preview) — Upload social-preview-dark-1280x640.png or the light alternative.
* For the README, copy the two readme SVG files from 06-github into .github/assets. Use the following snippet with those paths.

~~~html
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./.github/assets/readme-white.svg">
  <img alt="Hydra Maintainer" width="360" src="./.github/assets/readme-black.svg">
</picture>
~~~

## Complete kit

* 01-vector contains the editable SVG files. The serpent and lettering are paths. No fonts are required.
* 02-png contains transparent exports named by their actual dimensions. Choose twice the displayed width for high-density screens.
* 03-digital includes transparent lossless WebP and opaque JPEG alternatives.
* 04-print contains vector PDF and EPS artwork with black ink or the reverse on a black field. The TIFF files are transparent digital raster artwork tagged at 300 ppi. Use the vectors when scaling. Confirm stock, bleed and any white ink with the printer.
* 05-avatars includes padded squares for services that apply their own crop. Circle files already have transparent corners.
* 06-github contains the uploads described above.
* 07-web contains favicon files, touch icons and a sample manifest. Copy these files to the site root and adapt the paths in head.html and site.webmanifest to your deployment.
* 08-apps contains platform icon exports. Android density folders include foreground layers for adaptive icons. The iOS sizes are PNG sources for an asset catalog. ICO and ICNS are for Windows and macOS.
* 09-social contains headers, social cards, portrait and square posts, stories, slides, wallpaper and email signatures. Preview crops on the destination service before publishing.

All layouts are based on the approved 02 Serpent artwork. No existing project or account artwork is changed by extracting this package.
