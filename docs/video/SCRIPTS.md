# Sarthi videos: scripts (draft 2, short)

Two videos, each written as two columns (what you SEE | what you HEAR), so picture and voice are planned
together. All people, resumes, companies and jobs on screen are **fictional demo data** (demo profile "Meera
Iyer, backend developer, Pune").

| Video | Length | Words | Job |
|---|---|---|---|
| 1. What is Sarthi (top of the README) | ~40 s | ~80 | Say what Sarthi is and why it matters. Nothing more. |
| 2. How to use Sarthi (guide) | ~2 min | ~200 | Install to first application, in six steps. |

## Fundamentals these follow

- **One idea per video.** Video 1: *what it is*. Video 2: *how to get your first application out*. Anything
  else lives in the README.
- **And / But / Therefore** (Randy Olson's ABT) for video 1: the situation, the problem, what changes.
- **Hook in the first 3 seconds**, problem in one line, then the product. Outcomes, not features.
- **Written for the ear:** one idea per sentence, under ~15 words, active voice, "you", varied rhythm.
- **Pace ~130-140 words a minute**, with room for the picture to breathe.
- **The guide shows a workflow, not a feature tour:** each step names the exact button and shows its
  result. Details (settings, Telegram, sources) are left to the README.
- **Honest:** every claim matches what Sarthi does today. Nothing is sent without you unless you turn on
  auto-apply; CAPTCHAs go to you.
- **Muted-safe:** GitHub plays README videos without sound until clicked, so each line of video 1 also
  appears on screen as large type, and both videos ship with captions.

## Visual direction

No stock footage, no generic AI gradients or 3D blobs. Built from the brand:

- **The rein line.** Sarthi means *charioteer*; the logo is two reins forming an S. One indigo line draws
  itself through every scene: it sorts, carries and hands things over. Transitions are the line pulling
  the next scene in.
- **Editorial print look:** ivory paper (#F9F6EF), charcoal ink, indigo lines (#233A8B), saffron for the one
  thing that matters in each shot (#F4A024), teal for "done" (#20B486). Fine paper grain, generous margins.
- **Job posts are paper cards;** the real dashboard, recorded on demo data, sits in a clean browser frame,
  and the camera moves in to the button being named.
- **Motion:** eased and physical, type set word by word with the voice. 1920x1080, 30 fps.
- **Sound:** your voice, a quiet licence-clean music bed, soft paper sounds on key moments.

---

## Video 1: What is Sarthi (~40 seconds)

| # | SEE | HEAR |
|---|---|---|
| 1 | Browser tabs multiply until they tile the screen: job boards, career pages, the same form again. | Every morning: the same job sites. The same forms. |
| 2 | The tabs fold into a stack of paper job cards. Red ink circles appear: "5+ years", "US only", "Senior". | And most of those posts were never for you. |
| 3 | The rein line draws the wordmark **S**arthi; small beneath it: *सारथि · charioteer*. | Sarthi is an AI job assistant that runs on your own computer. |
| 4 | A storm of cards falls; the rein line sweeps through like a sieve. Counters: *~430 job sites · ~192,000 company career pages*. Most cards drift away greyed; three land, stamped 86, 78, 71. | It reads hundreds of job sites and about 192,000 company career pages, and keeps only the jobs you can get. |
| 5 | Real dashboard: **Apply** pressed. A letter writes itself; a form fills; **Submit** glows saffron. | Say apply, and it writes the letter, fills the form, and waits for your OK. |
| 6 | A padlock closes around the laptop. The S logo; under it *You choose the road. Sarthi holds the reins.* and **github.com/tech-shubh7/Sarthi**. | Free, open source, and your data stays with you. You choose the road. Sarthi holds the reins. |

~80 words · ~40 s.

---

## Video 2: How to use Sarthi (~2 minutes)

| Step | SEE | HEAR |
|---|---|---|
| Intro | The S logo; six numbered steps set in beside it. | Here's how to send your first application with Sarthi. Six steps. |
| 1. Install | Terminal: `git clone ...`, `cp .env.example .env`, `docker compose up -d`. The browser opens http://127.0.0.1:8765 and the dashboard appears with the **Get started** box. | Download Sarthi and start it. With Docker, that's one command. Then open this address in your browser. |
| 2. AI key | `.env` in an editor; a key (fictional, blurred) pasted after `SARTHI_GEMINI_API_KEY=`. Restart; *AI key added* turns teal. | Paste one free AI key, like Gemini's, into the settings file, and restart. |
| 3. Profile | **Settings → Profile**: the demo resume drops in; job titles, country and years typed; **Save profile**. | Add your resume, the jobs you want, your country and your years of experience. Save. |
| 4. Logins | **Settings → Job-site logins** → **Log in to LinkedIn**: the real LinkedIn login page opens; *Keep me signed in* circled; window closes. | Log in to LinkedIn or Naukri once, on the site's own page. Sarthi never sees your password. |
| 5. Apply | **Matches**: a row opens, ✓ Python, ✓ FastAPI, ✗ Kubernetes. **Apply** pressed. **Applications → Needs you**: the filled form's screenshot; **Submit** pressed; it moves to **Submitted**. | Matches arrive within the hour, with what you have and what's missing. Press apply. Sarthi writes the letter and fills the form. Check it, and press submit. |
| 6. When it needs you | Sidebar counts on **Solve CAPTCHA** and **Apply yourself**; the **Quick apply kit** page with its copy buttons. | When a site wants a human, like a CAPTCHA, the job waits here, with everything ready to finish in a minute. |
| Optional | **Settings → Automation**: *Auto-apply from this match* set to *85% or more*. A *5 min to cancel* timer on Activity. | Want it hands-free? Set an auto-apply line. Each one waits five minutes for you to cancel. |
| End | The S logo and the GitHub address. | That's it. Sarthi finds the jobs. You decide. |

~200 words · ~2 min with screen pauses.

---

## What I need from you

1. **Your OK on these scripts** (or changes).
2. **The voice:** your own recording of each line (WAV or MP3, one file per row is easiest), or a natural
   voice service such as ElevenLabs (its key in a local file, never in chat).
3. **OK to add a full ffmpeg** (~30 MB, Python package `imageio-ffmpeg`, in a scratch folder, not in Sarthi)
   to join picture, voice, music and captions.

Sources for the fundamentals: [VideoScribe](https://blog.videoscribe.co/how-to-write-the-perfect-explainer-video-script),
[Yum Yum Videos](https://www.yumyumvideos.com/blog/explainer-video-script/),
[NCSE on Randy Olson's ABT](https://ncse.ngo/and-therefore-randy-olson-and-art-science-storytelling-part-1),
[The eLearning Coach](https://theelearningcoach.com/elearning_design/the-art-of-writing-great-voice-over-scripts/),
[Microsoft script guidelines](https://support.microsoft.com/en-us/topic/script-guidelines-5b01bad7-9b62-498f-9dea-05e8c4faf68b),
[Labnol](https://labnol.org/software/tutorials/screencasting-tips-make-great-screencast-videos-with-scripts/3798).
