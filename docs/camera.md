# Camera setup guide

[← Back to README](../README.md)

PiNozCam uses the camera that is set up in OctoPrint. This guide says how to
place and test the camera, and what the PiNozCam tab shows.

## Choose a view

| Nozzle camera | Overview camera |
|---|---|
| Close to the nozzle. A small failure then fills more of the picture. | It sees the whole part during the whole print. In a closed printer this is the place of the chamber camera. |
| <img src="../assets/images/nozzle_cam_setup.jpg" alt="Example nozzle-camera position" width="420"> | <img src="../assets/images/overview_camera_setup.jpg" alt="Example overview-camera position" width="360"> |

## Installation checklist

1. Fix the camera so that it cannot shake.
2. Put a nozzle camera 5 to 10 cm from the nozzle. Put an overview camera so
   far away that it sees the whole print area.
3. Use even light. Make sure that no lamp shines into the lens.
4. Use at least 480p. A wide picture (16:9) fits the AI best. Other shapes work
   too, and PiNozCam does not stretch them.
5. Focus on the print, not on the background. If autofocus changes the focus
   while the print head moves, switch it off.
6. Clean the lens. Keep cables, clips and the print head out of the important
   area.
7. Set the camera up in OctoPrint. Then open
   **Settings → PiNozCam → AI Detection**, go to **Camera** and press **Test**.
   The answer says where the picture came from.
8. Start with **Alert only**. Draw an
   [Undetect Zone](detection-and-tuning.md#undetect-zone) over things that get
   a box and are no failure.

## Supported camera sources

To use the camera of OctoPrint, leave **Custom camera URL** empty. For another
camera, enter its address there:

```text
http://camera/webcam/?action=stream     # MJPEG stream
http://camera/webcam/?action=snapshot   # single picture (snapshot)
file:///home/pi/test.jpg                # test picture on the board
```

- PiNozCam finds out by itself which kind it is.
- RTSP, HLS and WebRTC addresses do not work here.
- When an MJPEG stream breaks, PiNozCam opens the same stream again and again.
- PiNozCam uses the flip and rotation settings of OctoPrint's camera, but not
  for a picture from a file.

The AI cannot read every stream of OctoPrint. It cannot read

- HLS and WebRTC,
- an address without the name of the board, such as `/webcam/?action=stream`,
- a stream that refuses it because of a login or a certificate,
- a stream address that does not answer, for example the old address of a board
  that is in another network now.

It then uses the snapshots of the same camera, with the settings that OctoPrint
has for them. So set the snapshot address in OctoPrint too.

If a stream worked before and then gives no picture for more than 30 seconds,
PiNozCam changes to the snapshots, if they work. If the snapshots give no
picture for 30 seconds, it tries the stream again. The next print starts with
the stream.

## The picture on the PiNozCam tab

**During a print** the tab shows one of these:

- the live video, if your browser can show the stream of OctoPrint. The live
  video has no boxes. When a picture counts as alarming, the tab shows that
  picture with its boxes for 3 seconds.
- the pictures that the AI checked, with their boxes, if there is no such
  stream.

**When nothing prints** the tab shows the live video, or a new picture about
once a second.

The tab shows pictures instead of video when:

- **Custom camera URL** is filled in,
- the stream is HLS,
- the camera is turned by 90 degrees and its stream is MJPEG.

The Undetect Zone is black in the pictures and in the video. The AI does not use
the video. When you leave the tab, the video stops.

On this tab a user of OctoPrint sees the camera only with the permission **Webcam** or
**Control PiNozCam**. The group **Operator** has both, **Read-only Access** has
**Webcam**.

### WebRTC video at home

Some systems, for example new versions of OctoPi, can run the program
**camera-streamer** for the camera. It can send real video (WebRTC), which needs
less data than MJPEG. To use it at home, enter this as the stream address of
OctoPrint's camera:

```text
webrtc://<your board>/webcam/webrtc
```

The browser then connects to the camera itself. When that is not possible, the
tab shows pictures, says why, and tries the video again by itself. Reasons are:

- the page is `https` and the camera is `http`,
- you are not at home and came in by another way than
  [remote access](remote-access.md),
- the browser cannot play WebRTC.

### Direct video through Remote Access

With [remote access](remote-access.md) you see the camera from outside. The
pictures normally go through your Cloudflare gateway as MJPEG.

If your camera runs with camera-streamer, the PiNozCam tab in a browser can show
direct video. This goes straight from your board to the browser and does not
pass Cloudflare. You set up nothing for it.

- The tab first shows one picture. The video follows after one or two seconds.
- When the direct way does not work, the tab shows the MJPEG pictures and tries
  again later. Some mobile networks do not allow the direct way.
- With direct video, the line **Live video, direct from the printer** is under
  the picture. Without this line you see MJPEG.
- On an iPhone in low power mode the line says **Tap here for direct video**.
- Direct video needs much less data: on a CM4 with 1280x720 it was 0.5 Mbit/s,
  and about 3 Mbit/s with MJPEG.
- You must be logged in to OctoPrint as a user with the permission **Webcam**.
- At most 4 viewers can have direct video at the same time.

**What the viewer learns:** the public address of your home, and the addresses
of your board in the home network. To find the public address, both sides ask a
server of Cloudflare (`stun.cloudflare.com`). The video does not go there.

Other cameras, the **Control** tab of OctoPrint and phone apps use the MJPEG
pictures. Only OctoApp can have direct video too: see
[Video in phone apps](remote-access.md#video).

## When there is no picture

**Press Test** in **Settings → PiNozCam → AI Detection → Camera**. The answer
says what is wrong.

**During a print** you get a message when no picture came for 30 seconds, and when
the camera is back: in Telegram, in Discord, from the webhook or as a browser
notification. In between, the AI sees nothing, but the print continues.

### No picture on an iPhone, iPad or in Safari

If only iPhone, iPad and Safari show no picture, the cause can be a USB camera
that camera-streamer runs in the format `MJPG`. Some of these cameras, for
example the Logitech C270, send pictures that Apple cannot read. Direct video
still works.

In the settings of camera-streamer, use the format `YUYV` for the camera. Then
restart camera-streamer.
