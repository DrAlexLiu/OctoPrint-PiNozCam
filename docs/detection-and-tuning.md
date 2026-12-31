# Detection logic and tuning guide

[← Back to README](../README.md)

This guide shows how PiNozCam finds a failure, and how you set it up for your
camera and printer.

## The short way

The settings are under **Settings → PiNozCam → AI Detection**.

1. Set **Action on Failure** to **Alert only**.
2. Leave **Sensitivity** at its default. The default fits your board.
3. Print some normal parts. Write down the false alerts and the missed failures.
4. If there are too many false alerts, go one step towards **Strictest**. If the
   AI missed failures, go one step towards **Loosest**.
5. If one fixed thing causes the alerts, do not change the sensitivity. Draw an
   [Undetect Zone](#undetect-zone) over it.
6. When the alerts were right in several prints, you can select **Pause** or
   **Stop**.

## How PiNozCam decides

Steps 1 to 4 are for each picture. Steps 5 to 7 are for all pictures in the Black
Box.

1. The AI puts boxes around possible failures. Each box has a score from 0 to 1.
   A high score means that the AI is sure.
2. A box counts only if its score is higher than **Score Threshold**.
3. PiNozCam adds the areas of the boxes that count. Where boxes lie over each
   other, the area counts once.
4. It divides this area by the area of the picture. If the result is higher than
   **Failure Area Threshold**, the picture is **alarming**.
5. PiNozCam keeps the results of the last 120 seconds (the default) in the
   **Black Box**. It holds results only, no video.
6. PiNozCam divides the number of alarming pictures by the number of all pictures
   in the Black Box. This is the **Failure ratio** on the PiNozCam tab.
7. When the ratio reaches **Failure Ratio Threshold**, PiNozCam does the
   **Action on Failure**. It does this once for each failure, and only on a
   picture that is alarming. You get this picture in the alert.

**An example.** The AI gives three boxes with the scores 0.95, 0.90 and 0.70.
The three thresholds are 0.87, 0.04 and 0.05 (**Medium**).

1. The boxes with 0.95 and 0.90 count. The box with 0.70 does not.
2. The two boxes cover 5% of the picture. This is more than 4%, so the picture
   is alarming.
3. 3 of 40 pictures in the Black Box are alarming. The ratio is 0.075. This is
   more than 0.05, so PiNozCam acts.

**At the start of a print** PiNozCam warms up: it fills the Black Box. This takes
as long as **Black Box Duration (s)** says, but 5 minutes at most. Until then it does
not alert, pause or stop. The tab says **AI warming up**, and the bar counts the
seconds down. The pictures of this time count: if the ratio is high at the end, the
next alarming picture is enough.

**After a gap** PiNozCam warms up again. A gap is more than 30 seconds without a
check: after a pause, after a camera error, or when the detection was off. If the
usual time between two checks is more than 10 seconds, a gap is longer than three
of these times. After a shorter gap there is no warm-up.

This warm-up takes the same time as the first one. If the interval is as long as the
Black Box or longer, there is no second warm-up.

**A gap during a warm-up** does not start the warm-up again. The time before the gap
and the time of the gap count. So a camera with many short errors delays an action by
one warm-up at most.

**One alarming picture** alone is often a false alarm. PiNozCam acts on it only if it
is enough in a full Black Box at the present speed of your board. Before the Black
Box is full for the first time, one alarming picture is never enough. After you
change a setting that changes this speed, for example **Min. Check Interval (s)**, it
is not enough for 10 pictures. A gap or a late picture does not change this.

**Two or more alarming pictures** need no full Black Box. PiNozCam compares them
with at least 20 pictures, or with the pictures of 30 seconds if these are more. If a
full Black Box holds fewer pictures, it uses that number.

If the ratio is high only because pictures are missing, PiNozCam does not act. The
tab says **AI warming up**.

**When you resume** a print that PiNozCam paused, the same failure does not pause
it again. If the failure goes away and comes back, PiNozCam acts again. The alarming
pictures from before the pause must leave the Black Box first. So after a short pause,
make sure that the failure is gone before you resume. PiNozCam cannot tell a new
failure in the first two minutes from the old one.

**When you change** the score, the area, the Black Box duration or the sensitivity,
PiNozCam empties the Black Box and warms up again. A change of the camera, of the
Undetect Zone or of **Sampling Interval (ms)** does the same. With the default Black
Box, PiNozCam does not act for 120 seconds after such a change.

The AI checks each picture alone. PiNozCam does **not** learn that a clip or a
cable is always there.

## Sensitivity presets

**Sensitivity** has five levels. Each level sets three values:

| Level | Default on | Detection score | Failure area | Failure ratio |
|---|---|---:|---:|---:|
| 1 Strictest | | 0.93 | 0.06 | 0.10 |
| 2 Strict | boards with an NPU or GPU, PC, Mac | 0.90 | 0.05 | 0.08 |
| 3 Medium | boards that use the ARM CPU, such as a Raspberry Pi | 0.87 | 0.04 | 0.05 |
| 4 Loose | | 0.84 | 0.03 | 0.03 |
| 5 Loosest | | 0.80 | 0.02 | 0.01 |

- **Strictest** gives the fewest false alerts and misses the most failures.
- **Loosest** gives the most false alerts and misses the fewest failures.
- If you change one of the three values by hand, the label says **Custom**.
- A level that you save always replaces the default.

**Why there are two defaults.** Boards with an NPU or GPU, PCs and Macs use a
larger AI model (1280x736). It sees more, so its default is stricter. ARM CPUs
use a smaller model (640x384 or 640x352).

The default stays the same when the NPU or GPU fails and the CPU takes over. An
ARM board with an NPU or GPU has the smaller model for its CPU. If you select
**CPU** in **Compute Backend** there for a long time, select **Medium** too.

## Undetect Zone

An Undetect Zone hides a part of the picture from the AI. Use it for things that
are always there: the print head, a bed clip, a cable, a logo. Do not cover the
place of the part: the AI sees nothing there.

1. Open the PiNozCam tab.
2. Press the button with the crossed-out eye, **Set Undetect Zone**.
3. Paint over the thing with **Brush** or **Rectangle**. **Eraser** and
   **Rect erase** remove paint.
4. Press **Save**. **Discard** closes the window and keeps the old zone.

If you move the camera, draw the zone again.

## All settings of AI Detection

| Setting | Default | Range | What it does |
|---|---|---|---|
| **Enable AI Failure Analysis** | on | | Off: no detection. The camera, Telegram, Discord, the webhook and remote access continue. |
| **Sensitivity** | 2 or 3 | 1 to 5 | See above. |
| **Failure Area Threshold** | 0.05 or 0.04 | 0.0001 to 1 | How much of the picture the boxes must cover. Lower means more sensitive. |
| **Score Threshold** | 0.90 or 0.87 | 0 to 1 | How sure the AI must be. Lower means more sensitive. |
| **Failure Ratio Threshold** | 0.08 or 0.05 | 0.01 to 1 | Which part of the pictures must be alarming. Lower means a faster reaction. |
| **Black Box Duration (s)** | 120 | 10 to 3600 | How far PiNozCam looks back. **Sensitivity** does not change it. |
| **Action on Failure** | Alert only | | **Alert only**, **Pause** or **Stop**. |
| **Detection Start Delay (s)** | 0 | 0 to 60000 | The wait after the start of a print. Use it for bed leveling and heating. A pause does not start it again. |
| **Compute Backend** | Auto | | Which chip does the work. **Auto** is right for almost everyone. |
| **CPU Cores Used** | 50% or 75% | 25%, 50%, 75% | See the [performance guide](performance.md#cpu-cores-and-print-quality). |
| **Min. Check Interval (s)** | 0 | 0 to 3600 | The shortest time between two checks. 0 means as fast as possible. |
| **Custom camera URL** | empty | | See the [camera guide](camera.md#supported-camera-sources). |

If Telegram, Discord, the webhook and browser notifications are off, you see a
failure only on the PiNozCam tab.

**Show advanced settings** shows three more. Most users do not need them.

| Setting | Default | Range | What it does |
|---|---|---|---|
| **Sampling Interval (ms)** | 200 | 10 to 1000 | Used only when the AI program cannot read the pictures of the camera itself. |
| **Max. Picture Age (s)** | 4 | 4 to 16 | How old a picture can be when the AI takes it. |
| **Picture Buffer Size** | 5 | 2 to 16 | From how many pictures PiNozCam selects the sharpest one. |

**Compute Backend**, **Detection Start Delay (s)**, **Max. Picture Age (s)** and
**Picture Buffer Size** take effect when the detection starts the next time. It
starts with each print and each time you resume a print.

## Slow boards: one picture can be enough

A slow board has few pictures in the Black Box. A Raspberry Pi Zero 2 W needs
about 2.4 seconds for a check, so it checks about 50 pictures in 120 seconds. One
alarming picture is then 2%. At **Loosest** (1%) this is enough. At **Medium**
(5%) PiNozCam needs three.

To prevent this, use a stricter level or a longer **Black Box Duration (s)**. The
[performance guide](performance.md#failure-ratio-resolution-on-a-slow-board) has
the numbers.

After a short pause or a camera error, the Black Box can hold few pictures. A board
that needs 1.5 seconds or more for a check then compares two alarming pictures with
20 pictures. This is 10%, and it is enough at each level. A faster board compares them
with the pictures of 30 seconds.

If the start of your prints causes false alerts, use **Detection Start Delay (s)**.
