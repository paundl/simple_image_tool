# AI generated image tool

## current feature set
* select outtakes and move to OUTTAKES folder
  * select a fodler with images (File -> Open Folder)
  * Navigate images with arrow keys
  * Tag outtake images with key [1]
  * Move outtake images to folder OUTTAKES (Actions -> Move to OUTTAKES)
  * Hash check for moved files before deleting the originals 
* videos (mp4, mov, mkv, avi, webm, mts, ...) are listed next to images
  * played inside the app: [space] play/pause, [←]/[→] seek 5 s, seek bar below the video
  * tagged and moved to OUTTAKES the same way as images

## requirements
* `pip install pillow mpv`
* video playback needs libmpv on the system (e.g. `sudo apt install libmpv2`); without it images still work

<img width="2004" height="1304" alt="image" src="https://github.com/user-attachments/assets/c9495ec2-625f-413c-bd39-e9af500d430d" />
