import asyncio
import logging
import os
import re
import time
from datetime import datetime
from config_utils import load_config

from providers.base import ProviderAdapter
from providers.gemini.dom import GeminiDOM

logger = logging.getLogger(__name__)


def save_with_metadata(p_img, original_img, output_path, extra_meta=None):
    """Save PNG preserving whitelisted GemiPersona metadata fields."""
    from PIL import PngImagePlugin
    meta = PngImagePlugin.PngInfo()
    whitelist = ["aspect_ratio", "prompt", "url", "upload_path"]
    for k, v in original_img.info.items():
        if k in whitelist:
            meta.add_text(k, str(v))
    if extra_meta:
        for k, v in extra_meta.items():
            if k in whitelist:
                meta.add_text(k, str(v))
    p_img.save(output_path, "PNG", pnginfo=meta)


def resolve_next_number(save_dir, prefix, padding, start, track_last):
    """Resolve the number to use for the next saved image.

    Neither mode ever returns an occupied number, and neither ever drops an
    image into a gap left by a deleted file — new images always land after the
    highest number in the folder.
      track_last=True  (Auto-track Last Number ON)  -> always highest
          existing number + 1, whether `start` is behind or ahead (an empty
          folder falls back to `start`).
      track_last=False (OFF) -> `start` (the caller's config number) is used as
          given; only a collision forces the append-after-highest repair.
    """
    def path_for(idx):
        return os.path.join(save_dir, f"{prefix}{str(idx).zfill(padding)}.png")

    if not track_last and not os.path.exists(path_for(start)):
        return start

    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)\.[a-zA-Z0-9]+$", re.IGNORECASE)
    highest = -1
    try:
        for filename in os.listdir(save_dir):
            m = pattern.match(filename)
            if m:
                highest = max(highest, int(m.group(1)))
    except Exception as scan_err:
        logger.debug(f"Error scanning save_dir: {scan_err}")

    if track_last and highest >= 0:
        resolved = highest + 1  # the folder decides, even when start is ahead
    else:
        resolved = max(start, highest + 1)
    # A number can still be taken by a name the pattern does not cover
    # (different extension, stray file); step past those too.
    while os.path.exists(path_for(resolved)):
        resolved += 1
    logger.info(f"naming: start={start} folder_max={highest} track_last={track_last} -> {resolved}")
    return resolved


class GeminiSequences(ProviderAdapter):
    """Operation sequences for the Gemini web UI.

    Each method implements the ordered steps a human would take on the Gemini page.
    Uses GeminiDOM for element location and self._e._page for Playwright execution.
    """

    BASE_URL = "https://gemini.google.com/app"

    def __init__(self, engine):
        self._e = engine
        self._dom = GeminiDOM()
        self._caps = {}

    async def _dismiss_overlays(self, max_attempts=5):
        """Close lingering image dialog / editing overlay so later clicks aren't intercepted."""
        for _ in range(max_attempts):
            try:
                state = await self._e._page.evaluate(
                    '() => ({dialog: !!document.querySelector("mat-dialog-container"),'
                    ' editor: !!document.querySelector("edit-toolbar-v2, .doodle-editing-column")})')
            except Exception:
                return False
            if not (state.get("dialog") or state.get("editor")):
                return True
            try:
                clicked = await self._e._page.evaluate(
                    '''() => {
                        const btn = document.querySelector('.cdk-overlay-container button[aria-label="Close"]');
                        if (btn) { btn.click(); return true; }
                        return false;
                    }''')
                if not clicked:
                    await self._e._page.keyboard.press("Escape")
            except Exception:
                try:
                    await self._e._page.keyboard.press("Escape")
                except Exception:
                    pass
            await asyncio.sleep(0.7)
        return False

    async def send_prompt(self, text):
        """Types text into Gemini's prompt area and sends it."""
        if not self._e.is_running:
            raise Exception("Browser Engine not started")

        # Target Gemini's prompt input (common selectors)
        prompt_selectors = [
            "div[aria-label='Enter a prompt for Gemini']",
            "div[aria-label='Enter a prompt here']",
            "div.ql-editor[contenteditable='true']",
            "textarea[aria-label='Enter a prompt for Gemini']",
            "textarea[aria-label='Enter a prompt here']",
            # 2026-12 variant front-end: a Lexical editor ("Describe your image" etc.).
            "div[role='textbox'][contenteditable='true'][data-lexical-editor='true']",
            # NOTE: "[contenteditable='true']" removed — too broad, causes Playwright
            # strict=True violation when multiple contenteditable elements exist (e.g.
            # after a popup is dismissed and Gemini re-renders its UI).
        ]

        target = None
        retry_waits = [0, 3, 5, 8]  # Progressive waits in seconds (first attempt is instant)
        for attempt, wait_sec in enumerate(retry_waits):
            if wait_sec > 0:
                logger.debug(f"Prompt input not found. Retrying in {wait_sec}s (attempt {attempt + 1}/{len(retry_waits)})...")
                await asyncio.sleep(wait_sec)
            for sel in prompt_selectors:
                try:
                    elem = self._e._page.locator(sel).first
                    if await elem.is_visible(timeout=2000):
                        target = elem
                        break
                except:
                    continue
            if target:
                break

        if not target:
            raise Exception("Could not find prompt input area on current page.")

        # Clear existing text if any (Gemini uses contenteditable often)
        await target.click()
        # For contenteditable, sometimes we need to select all and delete
        await self._e._page.keyboard.press("Control+A")
        await self._e._page.keyboard.press("Backspace")

        # Type the new prompt
        await target.fill(text) if await target.is_editable() else await target.type(text)

        return {"status": "filled", "prompt": text}

    async def attach_files(self, file_paths):
        """
        Smart Incremental Sync (Stem-Based):
        1. Scans Gemini DOM for existing attached filenames.
        2. Compares filenames by STEM (name without extension) to handle Gemini's auto-conversion/renaming.
        3. Only Adds/Removes the differences.
        """
        if not self._e.is_running:
            raise Exception("Browser Engine not started")

        def log_debug(msg):
            logger.info("[SYNC] %s", msg)

        # 1. Detection Phase: Get filenames currently in Gemini
        raw_labels = await self._e._page.evaluate('''() => {
            const buttons = Array.from(document.querySelectorAll('button[data-test-id="cancel-button"]'));
            return buttons.map(btn => btn.getAttribute('aria-label') || "").filter(l => l.length > 0);
        }''')

        attached_filenames = []
        for label in raw_labels:
            parts = label.split()
            low_parts = [p.lower() for p in parts]
            if "file" in low_parts:
                idx = low_parts.index("file")
                name = " ".join(parts[idx+1:]).strip()
            else:
                name = parts[-1].strip()
            if name.endswith('.'): name = name[:-1]
            attached_filenames.append(name.strip())

        # CRITICAL FIX: Match by STEM (filename without extension)
        # Because Gemini often renames .png to .jpg in the label.
        def get_stem(filename):
            return os.path.splitext(filename)[0].lower()

        attached_stems = [get_stem(n) for n in attached_filenames]

        # Build local target mapping by stem
        target_map = {}  # stem -> (original_name, full_path)
        for p in file_paths:
            base = os.path.basename(p)
            target_map[get_stem(base)] = (base, p)

        target_stems = list(target_map.keys())

        log_debug(f"Browser has (Raw): {attached_filenames}")
        log_debug(f"Target has (Raw): {[v[0] for v in target_map.values()]}")
        log_debug(f"Matching via stems: {attached_stems} vs {target_stems}")

        added_count = 0
        removed_count = 0

        try:
            # 2. Remove Phase: Delete files from browser whose STEM is NOT in target
            for i, stem in enumerate(attached_stems):
                if self._e._stop_automation_event.is_set(): break
                if stem not in target_stems:
                    real_name = attached_filenames[i]
                    try:
                        log_debug(f"Removing (Stem mismatch): {real_name}")
                        selector = f'button[data-test-id="cancel-button"][aria-label*="{real_name}"]'
                        btn = self._e._page.locator(selector).first
                        if await btn.is_visible():
                            await btn.click()
                            removed_count += 1
                            await self._e.interruptible_sleep(0.8)
                    except Exception as e:
                        log_debug(f"Remove failed: {real_name} -> {e}")

            # 3. Add Phase: Upload local files whose STEM is NOT in browser
            for stem, (orig_name, full_path) in target_map.items():
                if self._e._stop_automation_event.is_set(): break
                if stem not in attached_stems:
                    if not os.path.exists(full_path):
                        continue

                    try:
                        log_debug(f"Adding (New stem): {orig_name}")
                        async with self._e._page.expect_file_chooser(timeout=20000) as fc_info:
                            await self._e._page.evaluate('''() => {
                                const plusBtn = document.querySelector('button[aria-label="Upload & tools"]') ||
                                                document.querySelector('button[aria-label="Open upload file menu"]') ||
                                                document.querySelector('button[aria-label*="upload" i]') ||
                                                document.querySelector('button[aria-label*="Upload" i]');
                                if (plusBtn) {
                                    plusBtn.click();
                                } else {
                                    const gemsIcon = document.querySelector('mat-icon[data-mat-icon-name="add_2"]') ||
                                                   document.querySelector('mat-icon[fonticon="add"]');
                                    if (gemsIcon) { gemsIcon.closest('button').click(); }
                                }
                            }''')
                            await asyncio.sleep(1.2)
                            await self._e._page.evaluate('''() => {
                                const explicitIcon = document.querySelector('[data-test-id="local-images-files-uploader-icon"]');
                                if (explicitIcon) {
                                    const menuItem = explicitIcon.closest('.mat-mdc-menu-item, [role="menuitem"], button');
                                    if (menuItem) {
                                        menuItem.click();
                                        return;
                                    }
                                }

                                const opt = Array.from(document.querySelectorAll('.menu-text, span, .mdc-list-item__primary-text'))
                                                 .find(i => {
                                                     const txt = i.innerText.toLowerCase();
                                                     return txt.includes("upload") || txt.includes("attach");
                                                 });
                                if (opt) opt.click();
                            }''')
                            file_chooser = await fc_info.value
                            await file_chooser.set_files(full_path)

                        # PROACTIVE: Immediately check for the MMGen disclaimer after upload
                        await self.dismiss_agreement_popups()

                        added_count += 1
                        await self._e.interruptible_sleep(2.5)
                    except Exception as e:
                        log_debug(f"Add failed: {orig_name} -> {e}")
                else:
                    log_debug(f"Skipping (Stem already present): {orig_name}")

        except asyncio.CancelledError:
            pass

        ret = {
            "status": "success",
            "added": added_count,
            "removed": removed_count,
            "total_now": len(file_paths)
        }
        if self._e._stop_automation_event.is_set():
            ret["interrupted"] = True
        return ret

    async def clear_attachments(self):
        """
        Forcefully removes all file attachments from the Gemini UI.
        Matches all elements with data-test-id="cancel-button".
        """
        if not self._e.is_running:
            return {"status": "error", "message": "Browser not started"}

        try:
            sel = ('button[data-test-id="cancel-button"], '
                   'button[aria-label="close attachment" i], button[aria-label^="remove " i]')
            removed = 0
            # New-style chips ignore trusted pointer clicks (overlay swallows
            # them) but respond to synthetic JS clicks — inverse of the upload
            # menu. Click one per pass; cap passes to avoid looping forever on
            # a chip that refuses to die.
            for _ in range(20):
                hit = await self._e._page.evaluate(
                    '''(sel) => { const b = document.querySelector(sel);
                                  if (b) { b.click(); return 1; } return 0; }''',
                    sel)
                if not hit:
                    break
                removed += 1
                await asyncio.sleep(0.6)
            return {"status": "success", "removed": removed}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def submit_response(self, text=None, expect_attachments=False):
        """
        1. Injects prompt if provided.
        2. Presses Enter to submit.
        3. Monitors DOM for: Success (image), Quota Exceeded, or Policy Refusal.
        """
        if not self._e.is_running:
            raise Exception("Browser Engine not started")
        await self._dismiss_overlays()

        # Get the src of the last image on the page before we submit or monitor
        self._e._last_seen_src = await self._e._page.evaluate('''() => {
            const allResps = Array.from(document.querySelectorAll('section[data-test-id=model-response], model-response, structured-content-container.model-response-text, message-content'));
            const responses = allResps.filter(el => !allResps.some(parent => parent !== el && parent.contains(el)));
            if (responses.length === 0) return null;
            const lastResp = responses[responses.length - 1];
            const img = lastResp.querySelector('[data-testid=image-media-container] img, single-image img, img.generated-image, .generated-image img, .image-container img, img[alt*="generated" i], img[src^="blob:"]');
            return img ? img.src : null;
        }''')
        logger.debug(f"Success monitor: last seen image src = {self._e._last_seen_src[:60] if self._e._last_seen_src else 'None'}")

        if text:
            await self.send_prompt(text)
            # Submit only if we injected text
            await self._e._page.keyboard.press("Enter")
            logger.debug("Prompt submitted via Enter. Verifying submission...")

            # Brief pause then verify the prompt was actually submitted.
            # In the new Gemini UI (2026-05), Enter may not always trigger submit
            # if the input loses focus or the UI intercepts the keystroke.
            await asyncio.sleep(0.8)
            still_has_text = await self._e._page.evaluate('''() => {
                const editor = document.querySelector(".ql-editor, div[aria-label='Enter a prompt for Gemini'], div[aria-label='Enter a prompt here']");
                return !!(editor && editor.innerText && editor.innerText.trim().length > 0);
            }''')
            if still_has_text:
                logger.debug("Text still in input after Enter — falling back to button click.")
                try:
                    # New UI: button[aria-label="Send message"] inside gem-icon-button.submit
                    btn = self._e._page.locator(
                        'gem-icon-button.submit button[aria-label="Send message"], '
                        'gem-icon-button.send-button button[aria-label="Send message"], '
                        'button[aria-label="Send message"]'
                    ).first
                    if await btn.is_visible(timeout=2000):
                        await btn.click()
                        logger.debug("Fallback button click submitted.")
                    else:
                        logger.debug("Fallback button not visible — relying on Enter.")
                except Exception as _e:
                    logger.debug(f"Fallback click failed: {_e}")

            # CRITICAL: Dismiss "Creating content from images/files" popup
            await self.dismiss_agreement_popups()

            logger.debug("Monitoring for response...")
        else:
            logger.debug("Monitoring existing response (no prompt injected)...")

        # Load quota and refusal keywords from external JSON files
        quota_kws = ["quota exceeded", "daily limit", "reached your limit"]
        refused_kws = []
        try:
            from config_utils import load_quota_keywords, load_refused_keywords
            quota_kws = [k.lower() for k in load_quota_keywords()]
            refused_kws = load_refused_keywords()
        except Exception as e:
            logger.debug(f"Failed to load keyword files: {e}")

        logger.debug("Waiting for Gemini response...")

        has_started_generating = False
        start_gen_time = None
        idle_start_time = None
        last_logged_text = ""

        for _ in range(90):  # 180 seconds max
            if self._e._stop_automation_event.is_set():
                logger.debug("Stop signal received during monitoring. Bailing out.")
                # Also try to click the browser's stop button to halt generation
                try:
                    await self.stop_response()
                except:
                    pass
                return {"status": "stopped", "message": "Monitoring interrupted by stop signal."}

            data = await self._e._page.evaluate('''(args) => {
                const bodyText = document.body.innerText.toLowerCase();

                // 1. Quota check (text-based - these are standard system phrases)
                for (const kw of args.quota) {
                    if (bodyText.includes(kw)) return { status: "quota_exceeded", text: kw };
                }

                // Utility to check real visibility.
                // Uses getComputedStyle instead of offsetWidth/offsetHeight:
                // offsetWidth/offsetHeight return 0 in minimized windows even for visible
                // elements. getComputedStyle reads the CSS cascade and is always accurate
                // regardless of window state (minimized, headless, off-screen).
                const isVisible = (el) => {
                    if (!el) return false;
                    const s = window.getComputedStyle(el);
                    return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
                };

                // 2. Active generation signals (highest priority)
                // stopIcon: truly appears/disappears — DOM presence check is sufficient.
                // progressBar + activeLoadingContainer: Angular Material keeps these elements
                // in the DOM at all times (hidden via CSS). Must use isVisible() to avoid
                // permanently treating every state as "generating".
                // Stop/generating icon detection — covers both old and new Gemini UI.
                // In the new UI (2026-05), icons may use the "lumi-symbols" namespace
                // and may use stop_circle instead of plain stop.
                const stopIcon =
                    document.querySelector('button[aria-label="Stop response"]') ||
                    document.querySelector('mat-icon[data-mat-icon-name="stop"]') ||
                    document.querySelector('mat-icon[fonticon="stop"]') ||
                    document.querySelector('mat-icon[data-mat-icon-name="stop_circle"]') ||
                    document.querySelector('mat-icon[fonticon="stop_circle"]') ||
                    document.querySelector('mat-icon[data-mat-icon-namespace="lumi-symbols"][data-mat-icon-name="stop"]') ||
                    document.querySelector('mat-icon[data-mat-icon-namespace="lumi-symbols"][data-mat-icon-name="stop_circle"]') ||
                    // Fallback: any mat-icon inside the send-button area whose name is NOT arrow_upward/send
                    // (i.e., it has switched to a stop variant)
                    (() => {
                        const sendBtn = document.querySelector('gem-icon-button.submit mat-icon, gem-icon-button.send-button mat-icon');
                        if (!sendBtn) return null;
                        const n = sendBtn.getAttribute('data-mat-icon-name') || sendBtn.getAttribute('fonticon') || '';
                        // If the icon name is NOT a send variant, assume it's a stop variant
                        return (n && n !== 'arrow_upward' && n !== 'send' && n !== 'send_spark') ? sendBtn : null;
                    })();
                const progressBar = document.querySelector('mat-progress-bar');
                const activeLoadingContainer = document.querySelector('section.processing-state_container--processing');

                if (stopIcon || isVisible(progressBar) || isVisible(activeLoadingContainer)) {
                    // Refusal keywords loaded from refused_keywords.json via args.refused
                    const refusalKws = args.refused || [];
                    let genText = "";
                    if (activeLoadingContainer) {
                        // 2026-06 fix: Gemini can simultaneously show the processing spinner
                        // AND a refusal message in structured-content-container.processing-state-visible.
                        // Check that element first — if it contains refusal text the response is
                        // already decided even though the spinner is still running.
                        const processingVisible = document.querySelector('structured-content-container.processing-state-visible');
                        if (processingVisible) {
                            const pvText = (processingVisible.querySelector('.model-response-text') || processingVisible.querySelector('message-content') || processingVisible).innerText.trim();
                            if (pvText.length > 0 && refusalKws.some(kw => pvText.toLowerCase().includes(kw.toLowerCase()))) {
                                return { status: "refused", text: pvText };
                            }
                        }
                        // Extract text from the active loading container's specific spans
                        const labelSpan = activeLoadingContainer.querySelector('.processing-state_ext-name_label span');
                        const placeholderSpan = activeLoadingContainer.querySelector('.processing-state_ext-name_placeholder span');

                        if (labelSpan && labelSpan.textContent) {
                            genText = labelSpan.textContent.trim();
                        } else if (placeholderSpan && placeholderSpan.textContent) {
                            genText = placeholderSpan.textContent.trim();
                        } else {
                            const _cl = activeLoadingContainer.cloneNode(true);
                            _cl.querySelectorAll('.cdk-visually-hidden,[aria-hidden="true"]').forEach(function(e){e.remove();});
                            genText = _cl.textContent.trim();
                        }
                    } else {
                        // Extract regular streaming generation text
                        let allResps = Array.from(document.querySelectorAll('section[data-test-id=model-response], model-response, structured-content-container.model-response-text, message-content'));
                        const responses = allResps.filter(el => !allResps.some(parent => parent !== el && parent.contains(el)));
                        const lastResp = responses.length > 0 ? responses[responses.length - 1] : null;
                        if (lastResp) {
                            const contentNode = lastResp.querySelector('.model-response-text') || lastResp.querySelector('.message-content') || lastResp;
                            const _cl2 = contentNode.cloneNode(true);
                            _cl2.querySelectorAll('.cdk-visually-hidden,[aria-hidden="true"]').forEach(function(e){e.remove();});
                            genText = _cl2.textContent.trim();
                            // Detect refusal keywords in the current streaming response immediately,
                            // without requiring .response-footer.complete. Gemini streams the refusal
                            // text while the stop-icon is still visible; by the time sendReady fires
                            // the DOM may have restructured and respText becomes empty, causing the
                            // refusal to be misclassified as idle/error.
                            if (genText.length > 0 && refusalKws.some(kw => genText.toLowerCase().includes(kw.toLowerCase()))) {
                                return { status: "refused", text: genText };
                            }
                        }
                    }
                    return { status: "generating", text: genText };
                }

                // 3. Idle state (send button ready)
                // ROOT CAUSE: isVisible() uses offsetWidth/offsetHeight which can be 0
                // in a minimized window even when the element is logically "visible".
                //
                // NEW STRATEGY: Check DOM presence + semantic attributes instead.
                //
                // The outer container has data-test-id="send-button-container" and
                // receives the class "visible" when the send button is active/ready.
                // gem-icon-button has aria-disabled="false" when interactive.
                // Neither check requires layout dimensions — works in minimized windows.
                //
                // 2026-05 UPDATE: Gemini redesigned the submit button icon from "send"
                // to "arrow_upward" under the "lumi-symbols" icon namespace.
                //
                // CRITICAL FIX: In the new Gemini UI, the send-button-container div
                // keeps the "visible" class at ALL times (even while Gemini is generating).
                // We MUST require the "arrow_upward" (send-mode) icon to be present in
                // the button, to distinguish idle-ready from active-generating state.
                // Without this check, sendReady fires immediately after submission,
                // before Gemini even starts generating, causing false reset detections.
                const _sendModeSelectors = [
                    'mat-icon[data-mat-icon-name="arrow_upward"]',
                    'mat-icon[fonticon="arrow_upward"]',
                    'mat-icon[data-mat-icon-name="send"]',
                    'mat-icon[fonticon="send"]',
                    'mat-icon[data-mat-icon-name="send_spark"]',
                    'mat-icon[fonticon="send_spark"]',
                ];
                const _inSendMode = _sendModeSelectors.some(s => !!document.querySelector(s));
                const sendButtonExists = _sendModeSelectors.some(s => !!document.querySelector(s)) || !!(
                    document.querySelector('[data-test-id="send-button-container"]') ||
                    document.querySelector('gem-icon-button.send-button') ||
                    document.querySelector('gem-icon-button.submit') ||
                    document.querySelector('button[aria-label="Send message"]') ||
                    document.querySelector('button[aria-label*="Send" i]')
                );
                const isGenerating = !!(stopIcon || isVisible(progressBar) || isVisible(activeLoadingContainer));
                const sendReady = (_inSendMode && !!(
                    document.querySelector('[data-test-id="send-button-container"].visible') ||
                    document.querySelector('gem-icon-button.send-button[aria-disabled="false"]') ||
                    document.querySelector('gem-icon-button.submit[aria-disabled="false"]') ||
                    document.querySelector('button[aria-label="Send message"]:not([disabled])') ||
                    document.querySelector('button[aria-label*="Send" i]:not([disabled])')
                )) || (!isGenerating && !sendButtonExists);

                if (sendReady) {
                    let allResps = Array.from(document.querySelectorAll('section[data-test-id=model-response], model-response, structured-content-container.model-response-text, message-content'));
                    const responses = allResps.filter(el => !allResps.some(parent => parent !== el && parent.contains(el)));

                    // Metadata for reset detection
                    const editor = document.querySelector('.ql-editor');
                    const inputEmpty = !editor || !editor.innerText.trim();
                    const attachmentCount = document.querySelectorAll('button[data-test-id="cancel-button"], button[aria-label="close attachment" i], button[aria-label^="remove " i]').length;

                    // No conversation history visible - Gemini was reset or is a fresh session.
                    if (responses.length === 0) {
                        return {
                            status: "reset",
                            text: "",
                            inputEmpty: inputEmpty,
                            attachmentCount: attachmentCount
                        };
                    }

                    const lastResp = responses[responses.length - 1];
                    const imgEl = lastResp.querySelector('[data-testid=image-media-container] img, single-image img, img.generated-image, .generated-image img, .image-container img, img[alt*="generated" i], img[src^="blob:"]');
                    const hasImg = !!imgEl && imgEl.src && imgEl.src !== 'about:blank' && (!args.last_seen_src || imgEl.src !== args.last_seen_src);

                    // Filter out the 'XXX said' header portion
                    const contentNode = lastResp.querySelector('.model-response-text') || lastResp.querySelector('.message-content') || lastResp;
                    const respText = contentNode.innerText.trim();

                    if (hasImg) return { status: "success", text: respText };

                    // Refusal detection: keyword-only. completeFooter just means generation
                    // finished — it is NOT a refusal signal for text-only responses.
                    const refusalKws = args.refused || [];
                    const isTextRefusal = refusalKws.some(kw => respText.toLowerCase().includes(kw.toLowerCase()));

                    if (isTextRefusal && respText.length > 0) {
                        return { status: "refused", text: respText };
                    }

                    // Fallback: respText may be empty due to DOM restructuring after generation.
                    // Check body text so a refusal is never silently misclassified as idle/error.
                    if (respText.length === 0 && refusalKws.length > 0) {
                        const bodyText = document.body.innerText;
                        const bodyRefusal = refusalKws.some(kw => bodyText.toLowerCase().includes(kw.toLowerCase()));
                        if (bodyRefusal) {
                            const fallbackText = bodyText.slice(0, 500);
                            return { status: "refused", text: fallbackText };
                        }
                    }

                    // Otherwise treat as stopped or transitional
                    return { status: "idle_no_img", text: respText };
                }

                return { status: "loading", text: "" };
            }''', {"quota": quota_kws, "refused": refused_kws, "last_seen_src": self._e._last_seen_src})

            status = data['status']
            resp_text = data.get('text', '') or ''
            current_time = time.time()

            # If generating but JS returned no text, try to read the loading label
            # via Playwright's native locator (more reliable than evaluate for this)
            if status == "generating" and not resp_text:
                try:
                    locator = self._e._page.locator('section.processing-state_container--processing').first
                    if await locator.count() > 0:
                        jslog_attr = await locator.get_attribute('jslog') or ""
                        m = re.search(r'\["([^"]+)",0\]', jslog_attr)
                        if m:
                            resp_text = m.group(1)
                except Exception:
                    pass

            # Log any new status text (throttled to avoid noise)
            if resp_text and resp_text != last_logged_text and len(resp_text) > 2:
                flat = " ".join(resp_text.replace('\n', ' ').split())
                logger.debug(f"Gemini: \"{flat[:200]}\"")
                last_logged_text = resp_text

            if status == "generating":
                idle_start_time = None
                if not has_started_generating:
                    has_started_generating = True
                    start_gen_time = current_time

            if status == "success":
                logger.debug("Response successful: Image detected.")
                return {'status': 'done', 'has_image': True, 'text': resp_text}
            elif status == "quota_exceeded":
                logger.debug(f"Response failed: Quota exceeded.")
                return {"status": "error", "message": "Quota exceeded. Please wait before retrying."}
            elif status == "refused":
                return {'status': 'done', 'has_image': False, 'text': resp_text, 'refused': True}
            elif status == "idle_no_img":
                if resp_text:
                    logger.debug("Idle with text — completed text response.")
                    return {'status': 'done', 'has_image': False, 'text': resp_text}
                if not idle_start_time:
                    idle_start_time = current_time
                if has_started_generating and start_gen_time and (current_time - start_gen_time > 4.0):
                    logger.debug(f"Idle detected after {current_time - start_gen_time:.1f}s of generation.")
                    return {"status": "error", "message": "Stopped or failed to generate image."}
                elif (current_time - idle_start_time) > 8.0:
                    logger.debug("Sustained idle with no image and no text.")
                    return {"status": "error", "message": "Sustained idle with no image and no text."}
                else:
                    logger.debug("Idle detected - in grace period, continuing to monitor...")
            elif status == "reset":
                # Gemini reset to initial state (no conversation history)
                if has_started_generating:
                    # Was generating but now page is empty - definitely an unexpected reset
                    logger.debug("Gemini page was unexpectedly reset during generation.")
                    return {"status": "error", "message": "Gemini was reset unexpectedly."}

                # If we are NOT injecting a new prompt (monitoring a Redo) and we see a reset,
                # it means the Redo triggered a soft-reset. Return immediately to trigger recovery.
                if not text:
                    logger.debug("Gemini reset detected during Redo monitoring. Triggering recovery...")
                    return {"status": "reset", "message": "Gemini reset during Redo."}

                # Case: Initial Prompt Submission (text has value)
                input_empty = data.get('inputEmpty', True)
                attachment_count = data.get('attachmentCount', 0)

                # Signal 1: Prompt is still in the input box (Submission failed or page reset)
                # Note: We give it a few seconds grace period to clear
                if not input_empty:
                    if not hasattr(self, '_reset_watchdog_start') or self._reset_watchdog_start is None:
                        self._reset_watchdog_start = current_time
                    elif (current_time - self._reset_watchdog_start) > 6.0:
                        logger.debug("Prompt still remains in input box after 6s. Submission likely failed.")
                        self._reset_watchdog_start = None
                        return {"status": "reset", "message": "Prompt remains in input box."}

                # Signal 2: Missing attachments (Env reset)
                # If we expected attachments but they are gone, it's a reset.
                if expect_attachments and attachment_count == 0:
                    logger.debug("Expected attachments disappeared. Env reset detected.")
                    return {"status": "reset", "message": "Attachments missing during monitoring."}

                logger.debug("Waiting for conversation to appear...")
            else:
                # Any other status (generating, success, etc.) clears the watchdog
                self._reset_watchdog_start = None

            await asyncio.sleep(2)

        return {"status": "timeout", "message": "Timed out waiting for image response."}

    async def is_generating(self) -> bool:
        """Checks if the Gemini page is currently generating a response."""
        if not self._e.is_running or not self._e._page:
            return False
        return await self._e._page.evaluate('''() => {
            const isVisible = (el) => {
                if (!el) return false;
                const s = window.getComputedStyle(el);
                return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
            };
            const stopIcon =
                document.querySelector('button[aria-label="Stop response"]') ||
                document.querySelector('mat-icon[data-mat-icon-name="stop"]') ||
                document.querySelector('mat-icon[fonticon="stop"]') ||
                document.querySelector('mat-icon[data-mat-icon-name="stop_circle"]') ||
                document.querySelector('mat-icon[fonticon="stop_circle"]') ||
                document.querySelector('mat-icon[data-mat-icon-namespace="lumi-symbols"][data-mat-icon-name="stop"]') ||
                document.querySelector('mat-icon[data-mat-icon-namespace="lumi-symbols"][data-mat-icon-name="stop_circle"]');
            const progressBar = document.querySelector('mat-progress-bar');
            const activeLoadingContainer = document.querySelector('section.processing-state_container--processing');
            return !!(stopIcon || isVisible(progressBar) || isVisible(activeLoadingContainer));
        }''')

    async def get_last_response(self) -> dict:
        """Read the current text of the last model-response element in the DOM.
        Returns partial text if Gemini is still generating; empty string if none found."""
        try:
            text = await self._e._page.evaluate("""
                () => {
                    const els = document.querySelectorAll('model-response');
                    if (!els.length) return '';
                    const last = els[els.length - 1];
                    return last.innerText || last.textContent || '';
                }
            """)
            still_generating = await self._e._page.is_visible('button[aria-label="Stop response"]')
            return {"text": text.strip(), "done": not still_generating}
        except Exception as e:
            return {"text": "", "done": False, "error": str(e)}

    async def redo_response(self):
        """
        Triggers Gemini's redo (regenerate) action.
        Handles both the single button redo and the menu-based 'Try again' redo.
        """
        if not self._e.is_running:
            raise Exception("Browser Engine not started")

        await self._dismiss_overlays()

        # 1. Scroll to reveal Redo if hidden
        await self._e._page.evaluate('window.scrollTo(0, document.body.scrollHeight)')
        await asyncio.sleep(0.5)

        # 2. Click redo/refresh button (target the latest turn's button)
        btn_info = await self._e._page.evaluate('''() => {
            const findLastBtn = (sel) => {
                const btns = Array.from(document.querySelectorAll(sel));
                return btns.length > 0 ? btns[btns.length - 1] : null;
            };
            const allIcons = Array.from(document.querySelectorAll('mat-icon[data-mat-icon-name="refresh"], mat-icon[fonticon="refresh"]'));
            const refreshIcon = allIcons.length > 0 ? allIcons[allIcons.length - 1] : null;

            let redoBtn = findLastBtn('regenerate-button button') ||
                          findLastBtn('button[aria-label="Redo"]');

            if (!redoBtn && refreshIcon) {
                redoBtn = refreshIcon.closest('button') || refreshIcon.closest('[role="button"]') || refreshIcon.parentElement;
            }

            if (redoBtn) {
                redoBtn.scrollIntoView({behavior: "instant", block: "center"});
                redoBtn.setAttribute('data-automation-temp-redo', 'true');
                return "found";
            }
            return "not_found";
        }''')

        if btn_info == "not_found":
            logger.debug("Redo button not found.")
            return {"status": "error", "message": "Redo button not found on page."}

        # Dismiss any image dialog Gemini auto-reopened, then JS-click (bypasses pointer interception)
        await self._dismiss_overlays()
        clicked = await self._e._page.evaluate('''() => {
            const btn = document.querySelector('[data-automation-temp-redo="true"]');
            if (btn) { btn.click(); btn.removeAttribute('data-automation-temp-redo'); return true; }
            return false;
        }''')
        if not clicked:
            return {"status": "error", "message": "Redo button vanished before click."}

        # Wait briefly for sub-menu if it exists
        await asyncio.sleep(1.0)

        # 3. Click "Try again" menu option if present
        try_again_info = await self._e._page.evaluate('''() => {
            const findByText = (txt) => Array.from(document.querySelectorAll('gem-menu-item, gem-menu-item-content, .menu-text, span, button'))
                                            .reverse()
                                            .find(b => b.innerText.toLowerCase().includes(txt));
            let tryAgain = findByText("try again");
            if (tryAgain) {
                tryAgain.setAttribute('data-automation-temp-tryagain', 'true');
                return "found";
            }
            return "not_found";
        }''')

        if try_again_info == "found":
            await self._e._page.evaluate('''() => {
                const el = document.querySelector('[data-automation-temp-tryagain="true"]');
                if (el) { el.click(); el.removeAttribute('data-automation-temp-tryagain'); }
            }''')
            result = "REDO_WITH_TRY_AGAIN"
        else:
            result = "REDO_CLICKED"

        logger.debug(f"Redo triggered: {result}")
        # Ensure the UI has transitioned to 'generating' before returning
        for _ in range(15):
            await asyncio.sleep(0.5)
            is_gen = await self._e._page.evaluate('''() => {
                return !!document.querySelector('mat-progress-bar') ||
                       !!document.querySelector('mat-icon[data-mat-icon-name="stop"]') ||
                       !!document.querySelector('section.processing-state_container--processing') ||
                       !!document.querySelector('.image-gen-shimmer-placeholder');
            }''')
            if is_gen:
                break
        return {"status": "success", "message": f"Redo action sent ({result})."}

    async def stop_response(self):
        """
        Clicks the 'Stop' button (square icon) if it exists.
        Returns immediately without waiting for confirmation to keep the UI responsive.
        """
        if not self._e.is_running:
            raise Exception("Browser Engine not started")

        logger.debug("Attempting to stop response via 'stop' icon...")

        stopped = await self._e._page.evaluate('''() => {
            const stopIcon = document.querySelector('button[aria-label="Stop response"]') || document.querySelector('mat-icon[data-mat-icon-name="stop"]');
            if (stopIcon) {
                const btn = stopIcon.closest('button');
                if (btn) {
                    btn.click();
                    return true;
                }
            }
            return false;
        }''')

        if stopped:
            logger.debug("Stop command sent successfully.")
            return {"status": "success", "message": "Response stop command triggered."}
        else:
            logger.debug("Stop icon not found.")
            return {"status": "ignored", "message": "No active 'stop' icon found to click."}

    async def new_chat(self, target_url: str = None):
        """
        Clicks the 'New chat' button in the Gemini sidebar.
        If target_url is a Gem URL, it navigates directly instead.
        """
        if not self._e.is_running:
            raise Exception("Browser Engine not started")
        await self._dismiss_overlays()



        # 1. Smarter Navigation for Gems
        current_target = target_url
        if not current_target:
            # Try to read from config if not provided using standard utility
            try:
                cfg = load_config()
                current_target = cfg.get("browser_url")
            except:
                pass

        if current_target and "gemini.google.com/gem/" in current_target:
            logger.debug(f"Gem URL detected: {current_target}")
            await self._e.navigate(current_target)
            await asyncio.sleep(2.0)
            return {"status": "success", "message": "Navigated to Gem URL directly."}

        logger.debug("Attempting to trigger New Chat via UI...")

        # Wait for the SPA shell to actually finish bootstrapping before we touch
        # the DOM. On a cold engine start /engine/start returns at domcontentloaded,
        # long before Gemini's Angular app renders the sidebar; running the click
        # evaluate against that half-loaded page throws "execution context was
        # destroyed" (surfaces as HTTP 500) or leaves discover_capabilities hanging.
        # Best-effort, bounded: if it times out we fall through to the existing
        # NOT_FOUND -> navigate-to-/app fallback below.
        try:
            await self._e._page.wait_for_selector(
                '[data-test-id="new-chat-button"], '
                "a[aria-label='New chat'], "
                "div[aria-label='Enter a prompt for Gemini'], "
                "div[aria-label='Enter a prompt here'], "
                "div.ql-editor[contenteditable='true']",
                state="visible",
                timeout=20000,
            )
        except Exception:
            logger.debug("new_chat: SPA shell not ready within 20s — proceeding, fallback will handle it.")

        # Try finding the element using a robust set of selectors (handling wrapper tag changes)
        result = await self._e._page.evaluate('''() => {
            const btn = document.querySelector('[data-test-id="new-chat-button"]') ||
                        document.querySelector('side-nav-action-button[data-test-id="new-chat-button"]') ||
                        document.querySelector('gem-nav-list-item[data-test-id="new-chat-button"]');
            if (btn) {
                // The actual clickable element might be the anchor or button inside
                const link = btn.querySelector('a[aria-label="New chat"]') ||
                             btn.querySelector('a') ||
                             btn.querySelector('button');
                if (link) {
                    link.click();
                    return "CLICKED_INNER_ELEMENT";
                }
                btn.click();
                return "CLICKED_CONTAINER";
            }
            // Fallback: search globally for any anchor or button with "New chat" aria-label
            const fallbackLink = document.querySelector('a[aria-label="New chat"]') ||
                                 document.querySelector('button[aria-label="New chat"]');
            if (fallbackLink) {
                fallbackLink.click();
                return "CLICKED_FALLBACK_LINK";
            }
            return "NOT_FOUND";
        }''')

        if result == "NOT_FOUND":
            logger.debug("New Chat button not found — navigating to /app as fallback.")
            await self._e.navigate("https://gemini.google.com/app")
            await asyncio.sleep(2.0)
            return {"status": "success", "message": "Navigated to /app as fallback."}

        logger.debug(f"New Chat clicked ({result}). Waiting for URL to return to /app...")

        # Gemini conversation URLs look like /app/3ddfc96f7c564ffb (no /c/ prefix).
        # After clicking New Chat the URL returns to the bare /app path.
        # If we're already at /app (no prior conversation), skip the wait.
        url_before = self._e._page.url
        already_clean = url_before.rstrip("/").endswith("/app")
        if not already_clean:
            deadline = time.time() + 8.0
            while time.time() < deadline:
                await asyncio.sleep(0.3)
                current_url = self._e._page.url
                if current_url.rstrip("/").endswith("/app"):
                    logger.debug(f"new_chat: URL returned to /app ({current_url})")
                    break
            else:
                logger.debug(f"new_chat: URL did not return to /app within 8s (still {self._e._page.url}) — proceeding anyway.")
        else:
            logger.debug("new_chat: already at /app, no wait needed.")

        # Wait for prompt input to be ready
        try:
            await self._e._page.wait_for_selector(
                "div[aria-label='Enter a prompt for Gemini'], "
                "div[aria-label='Enter a prompt here'], "
                "div.ql-editor[contenteditable='true']",
                state="visible",
                timeout=5000,
            )
        except Exception:
            logger.debug("new_chat: prompt input did not appear within 5s.")

        # Scan-on-ready: populate _caps on the FIRST new chat of a browser
        # session only (providers are recreated on browser restart, so _caps
        # empty == fresh session). Subsequent new chats (redo recovery,
        # account switch) reuse the cached scan — the web app's menus don't
        # change mid-session. apply_settings validates against _caps.
        if not self._caps:
            try:
                data = await self.discover_capabilities()
                # Only cache a scan that actually found models: a scan with
                # empty results (selector drift) must stay uncached so the next
                # new_chat retries instead of pinning empty caps for the session.
                if data.get("models"):
                    self._caps = {
                        "models": data.get("models", []),
                        "main_tools": data.get("main_tools", []),
                        "sub_tools": data.get("sub_tools", {}),
                        "thinking_levels": data.get("thinking_levels", []),
                    }
                    logger.debug(f"Scan-on-ready cached: {len(self._caps['models'])} models, "
                              f"{len(self._caps['main_tools'])} tools")
                else:
                    logger.debug("Scan-on-ready found no models. _caps unchanged.")
            except Exception as exc:
                logger.debug(f"Scan-on-ready error (non-fatal): {exc}")

        return {"status": "success", "message": f"New chat started (url={self._e._page.url})."}

    async def dismiss_agreement_popups(self):
        """
        Detects and clicks 'Agree' or 'Got it' buttons in modal dialogs.
        Specifically handles the 'Creating content from images and files' popup.
        """
        if not self._e.is_running or not self._e._page:
            return

        # Target buttons with specific text patterns and data-test-ids
        popup_selectors = [
            'button[data-test-id="upload-image-agree-button"]',  # Precise MMGen Agree
            "button:has-text('Agree')",
            "button:has-text('I agree')",
            "button:has-text('Got it')",
            "button:has-text('Confirm')",
            "button:has-text('同意')"  # Support for Chinese UI
        ]

        try:
            # We use a very short timeout - if it's there, we kill it; if not, we move on.
            for selector in popup_selectors:
                btn = self._e._page.locator(selector).first
                if await btn.is_visible(timeout=1500):
                    logger.debug(f"Popup detected. Clicking: {selector}")
                    await btn.click()
                    await asyncio.sleep(1.0)  # Grace period for animation
                    return True
        except Exception:
            # Silence timeouts - if button isn't found/visible, it's not a failure
            pass
        return False

    # ── 2026-12 redesign: "Upload and tools" is now one gem-menu ──────────────
    # Upload items are gem-menu-item[role=menuitem]; tools are
    # gem-menu-item[role=menuitemcheckbox] carrying aria-checked. "More uploads"
    # and "More tools" expand inline, accordion-style (opening one collapses the other).
    # Shared JS: visible menu items of either front-end, and their label (the first
    # text line that is not a Material icon ligature such as "attach_file").
    _GEM_ITEMS_JS = """const items = () => [...document.querySelectorAll(
            'gem-menu-item, [role=menuitem], [role=menuitemcheckbox]')]
        .filter(e => e.checkVisibility({visibilityProperty: true, opacityProperty: true})
                     && !e.parentElement.closest('[role=menuitem], [role=menuitemcheckbox]'));
    const label = e => ((e.innerText || '').split('\\n').map(t => t.trim())
        .filter(t => t && !/^[a-z0-9_]+$/.test(t))[0] || '');
    const norm = t => t.toLowerCase().replace(/s$/, '');"""
    _GEM_LABELS_JS = ("() => { " + _GEM_ITEMS_JS + """
        return items().map(e => [label(e), e.getAttribute('role'), e.getAttribute('aria-checked')]); }""")

    async def _gem_menu_open(self) -> bool:
        """Open the Upload-and-tools gem-menu. False if this UI has no gem-menu."""
        page = self._e._page
        if await page.locator('gem-menu-item:visible, [role="menuitemcheckbox"]:visible').count():
            return True
        for sel in ('button[aria-label="Upload and tools"]', 'button.toolbox-drawer-button',
                    'button[aria-label*="input menu" i]'):
            loc = page.locator(sel).first
            try:
                if await loc.is_visible(timeout=1500):
                    await loc.click(timeout=3000)
                    await page.locator('gem-menu-item:visible, [role="menuitemcheckbox"]:visible'
                                       ).first.wait_for(timeout=4000)
                    return True
            except Exception:
                continue
        return False

    async def _gem_menu_labels(self) -> list:
        return await self._e._page.evaluate(self._GEM_LABELS_JS)

    async def _gem_menu_click(self, label: str) -> bool:
        """JS-click the visible gem-menu-item whose first line equals label."""
        return await self._e._page.evaluate("(name) => { " + self._GEM_ITEMS_JS + """
            const it = items().find(e => norm(label(e)) === norm(name));
            if (!it) return false;
            it.click();
            return true;
        }""", label)

    async def _gem_menu_scan(self):
        """(main_tools, sub_tools, ai_base, upload_base) from the gem-menu, or None."""
        if not await self._gem_menu_open():
            return None
        base = await self._gem_menu_labels()
        main = [l for l, _, _ in base]
        sub = {}
        for group in ("More uploads", "More tools"):
            if group in main and await self._gem_menu_click(group):
                await asyncio.sleep(1.2)
                now = [l for l, _, _ in await self._gem_menu_labels()]
                sub[group] = [l for l in now if l not in main]
        ai_base = [l for l, role, _ in base if role == 'menuitemcheckbox']
        upload_base = [l for l, role, _ in base
                       if role == 'menuitem' and not l.startswith('More ')]
        await self._e._page.keyboard.press("Escape")
        await asyncio.sleep(0.3)
        return main, sub, ai_base, upload_base

    async def _gem_menu_select_tool(self, name: str):
        """Select a tool in the tools menu. True/False, or None if no such menu.

        Proof of success is the composer's "Deselect <tool>" chip, which both live
        front-ends show; a click's own verdict is not trusted (one variant renders
        its menu late and swallows early clicks).
        """
        page = self._e._page
        # Chip labels differ per front-end ("Deselect Images" / "Deselect Create
        # images"); the tool name's last word, singular, matches both.
        key = name.split()[-1].lower().rstrip('s').replace('"', '')
        chip = page.locator(f'button[aria-label^="Deselect" i][aria-label*="{key}" i]:visible')
        if await chip.count():
            return True  # already active; clicking the item again would turn it off
        if not await self._gem_menu_open():
            return None
        ok = False
        for _attempt in range(2):
            if not await self._gem_menu_open():
                break
            for _ in range(10):  # the menu may render a beat after it opens
                if await self._gem_menu_labels():
                    break
                await asyncio.sleep(0.5)
            target = None
            for group in (None, "More tools", "More uploads"):
                if group and await self._gem_menu_click(group):
                    await asyncio.sleep(1.2)
                for l, role, checked in await self._gem_menu_labels():
                    if l.lower().rstrip('s') == name.lower().rstrip('s'):
                        target = (l, checked)
                        break
                if target:
                    break
            if not target:
                break
            if target[1] != 'true':
                await self._gem_menu_click(target[0])
            await asyncio.sleep(1.2)
            if await chip.count() or target[1] == 'true':
                ok = True
                break
        if await page.locator('gem-menu-item:visible, [role="menuitemcheckbox"]:visible').count():
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.3)
        return ok

    async def apply_settings(self, model=None, tool=None, sub_tool=None, thinking_level=None):
        """Applies model, thinking level, and/or tool to the Gemini UI."""
        model_name = model
        tool_name = tool
        if not self._e.is_running:
            return {"status": "error", "message": "Browser not started"}

        # Normalise "default" sentinel → no-op (leave tool unchanged)
        if tool_name and tool_name.lower() == "default":
            tool_name = None

        # ── Validate against live-scanned capabilities ──────────────────
        # If _caps is empty (e.g. no new_chat was called), scan once now.
        if not self._caps:
            try:
                data = await self.discover_capabilities()
                # Same guard as new_chat's scan-on-ready: don't cache an empty scan.
                if data.get("models"):
                    self._caps = {
                        "models": data.get("models", []),
                        "main_tools": data.get("main_tools", []),
                        "sub_tools": data.get("sub_tools", {}),
                        "thinking_levels": data.get("thinking_levels", []),
                    }
                    logger.debug("apply_settings: lazy _caps populated via discover_capabilities")
            except Exception as exc:
                logger.debug(f"apply_settings: lazy discover failed (non-fatal): {exc}")

        def _partial_match(name: str, options: list[str]) -> str | None:
            """Return the first option that partial/case-insensitive matches `name`,
            using the same logic as the JS click code (startsWith both ways)."""
            nl = name.lower()
            for opt in options:
                ol = opt.lower()
                if ol.startswith(nl) or nl.startswith(ol):
                    return opt
            return None

        if self._caps:
            # Validate model
            if model_name:
                models = self._caps.get("models", [])
                if models and not _partial_match(model_name, models):
                    return {
                        "status": "error",
                        "message": f"model '{model_name}' not found in live UI. "
                                   f"Available: {models}",
                    }
            # Validate tool — check main_tools + all sub_tools values
            if tool_name:
                all_tools = list(self._caps.get("main_tools", []))
                for sub_list in self._caps.get("sub_tools", {}).values():
                    all_tools.extend(sub_list)
                if all_tools and not _partial_match(tool_name, all_tools):
                    return {
                        "status": "error",
                        "message": f"tool '{tool_name}' not found in live UI. "
                                   f"Available: {all_tools}",
                    }
            # Validate thinking level
            if thinking_level:
                levels = self._caps.get("thinking_levels", [])
                if levels and not _partial_match(thinking_level, levels):
                    return {
                        "status": "error",
                        "message": f"thinking_level '{thinking_level}' not found in live UI. "
                                   f"Available: {levels}",
                    }

        applied = []
        try:
            # 1. Apply Model
            if model_name:
                logger.debug(f"Applying model: {model_name}")
                await self._e._page.click('button[data-test-id="bard-mode-menu-button"]')
                await asyncio.sleep(0.8)
                clicked = await self._e._page.evaluate('''(name) => {
                    const items = Array.from(document.querySelectorAll(
                        'gem-menu-item[data-test-id^="bard-mode-option-"]'
                    ));
                    const target = items.find(i => {
                        const raw = (i.querySelector("span.label") || i).innerText
                                        .split("\\n")[0].trim().toLowerCase();
                        return raw.startsWith(name.toLowerCase()) || name.toLowerCase().startsWith(raw);
                    });
                    if (target) { target.click(); return true; }
                    return false;
                }''', model_name)
                await asyncio.sleep(1.5)
                applied.append(f"model={'ok' if clicked else 'not found'}")

            # 2. Apply Thinking Level (requires model menu to be open — re-open after model click)
            if thinking_level:
                logger.debug(f"Applying thinking level: {thinking_level}")
                await self._e._page.click('button[data-test-id="bard-mode-menu-button"]')
                await asyncio.sleep(0.8)

                # Trigger sub-menu via JS mouseenter (Playwright hover() collapses the menu)
                expanded = await self._e._page.evaluate('''() => {
                    const item = document.querySelector('gem-menu-item[value="thinking_level"]');
                    if (!item) return false;
                    item.dispatchEvent(new MouseEvent("mouseenter", {bubbles: true}));
                    item.dispatchEvent(new MouseEvent("mouseover",  {bubbles: true}));
                    return true;
                }''')

                if expanded:
                    await asyncio.sleep(0.8)
                    clicked = await self._e._page.evaluate('''(level) => {
                        const parent = document.querySelector('gem-menu-item[value="thinking_level"]');
                        if (!parent) return false;
                        let el = parent.nextElementSibling;
                        while (el) {
                            if (el.hasAttribute("popover") || el.classList.contains("cdk-overlay-popover")) {
                                const items = Array.from(el.querySelectorAll("gem-menu-item"));
                                const target = items.find(i => {
                                    const lbl = i.querySelector("span.label");
                                    return lbl && lbl.innerText.trim().toLowerCase() === level.toLowerCase();
                                });
                                if (target) { target.click(); return true; }
                                return false;
                            }
                            el = el.nextElementSibling;
                        }
                        return false;
                    }''', thinking_level)
                    await asyncio.sleep(1.0)
                    applied.append(f"thinking={'ok' if clicked else 'not found'}")
                else:
                    applied.append("thinking=no submenu item")

                await self._e._page.keyboard.press("Escape")
                await asyncio.sleep(1.0)

            # 3. Apply Tool
            gem_ok = None
            if tool_name:
                gem_ok = await self._gem_menu_select_tool(tool_name)
                if gem_ok is not None:
                    applied.append(f"tool={'ok' if gem_ok else 'not found'}")
            if tool_name and gem_ok is None:
                logger.debug(f"Applying tool: {tool_name}")
                # Open Tools drawer
                opened_drawer = False
                for sel in ['button[aria-label="Upload & tools"]', 'button.toolbox-drawer-button']:
                    try:
                        loc = self._e._page.locator(sel).first
                        if await loc.is_visible(timeout=1500):
                            await loc.click()
                            logger.debug(f"Toolbox drawer opened via: {sel}")
                            opened_drawer = True
                            break
                    except Exception:
                        pass
                if not opened_drawer:
                    logger.debug("Toolbox drawer button not found — trying JS fallback")
                    await self._e._page.evaluate('''() => {
                        const b = Array.from(document.querySelectorAll("button"))
                                       .find(b => b.getAttribute("aria-label") === "Upload & tools"
                                               || b.classList.contains("toolbox-drawer-button"));
                        if (b) b.click();
                    }''')
                await asyncio.sleep(1.0)
                drawer_opened = False
                try:
                    await self._e._page.wait_for_selector(
                        'mat-action-list button[role="menuitem"]',
                        state='visible', timeout=5000
                    )
                    await asyncio.sleep(0.5)
                    drawer_opened = True
                    logger.debug(f"Tool drawer open (upload buttons visible), looking for: {tool_name}")
                except Exception:
                    logger.debug("Upload buttons not visible after drawer open attempt")

                def _js_match_upload(name: str) -> str:
                    # Photos uses .menu-text.gem-menu-item-label; Notebooks uses .gem-menu-item-label only
                    return f'''(name) => {{
                        const btns = Array.from(document.querySelectorAll(
                            'mat-action-list button[role="menuitem"]'
                        ));
                        const target = btns.find(b => {{
                            const el = b.querySelector("span.gem-menu-item-label")
                                    || b.querySelector(".menu-text.gem-menu-item-label")
                                    || b.querySelector(".menu-text")
                                    || b.querySelector(".gem-menu-item-label")
                                    || b.querySelector(".mdc-list-item__primary-text");
                            const txt = el ? el.innerText.split("\\n")[0].trim() : b.innerText.split("\\n")[0].trim();
                            return txt.toLowerCase() === name.toLowerCase();
                        }});
                        if (target) {{ target.click(); return true; }}
                        return false;
                    }}'''

                def _js_match_ai(name: str) -> str:
                    return f'''(name) => {{
                        const menu = document.getElementById("toolbox-drawer-menu");
                        if (!menu) return false;
                        const items = Array.from(menu.querySelectorAll("toolbox-drawer-item"));
                        const target = items.find(i => {{
                            const lbl = i.querySelector(".label.gds-label-l, .label.gem-menu-item-label, .mdc-list-item__primary-text");
                            return lbl && lbl.innerText.toLowerCase().includes(name.toLowerCase());
                        }});
                        if (target) {{ const b = target.querySelector("button"); if (b) b.click(); return !!b; }}
                        return false;
                    }}'''

                # Pass 1: visible upload items (Upload files, Add from Drive)
                clicked = await self._e._page.evaluate(_js_match_upload(tool_name), tool_name)

                if not clicked:
                    logger.debug(f"Pass 1 (upload base) miss for '{tool_name}' — trying more-upload expansion")
                    # Pass 2: expand "More uploads" then retry (Photos, Notebooks)
                    more_up = self._e._page.locator('button.more-upload-button').first
                    if await more_up.is_visible(timeout=2000):
                        await more_up.click()
                        logger.debug("More uploads expanded, waiting for sub-items...")
                        await asyncio.sleep(1.5)
                        clicked = await self._e._page.evaluate(_js_match_upload(tool_name), tool_name)
                        if not clicked:
                            await self._e._page.keyboard.press("Escape")
                            await asyncio.sleep(0.3)

                if not clicked:
                    # Pass 3: visible AI tools (Create image, Canvas)
                    clicked = await self._e._page.evaluate(_js_match_ai(tool_name), tool_name)

                if not clicked:
                    logger.debug(f"Pass 3 (ai base) miss for '{tool_name}' — trying more-tools expansion")
                    # Pass 4: expand "More tools" then retry (Create music, Guided learning)
                    more_tools = self._e._page.locator('button.more-tools-button').first
                    if await more_tools.is_visible(timeout=1000):
                        await more_tools.click()
                        await asyncio.sleep(0.5)
                        clicked = await self._e._page.evaluate(_js_match_ai(tool_name), tool_name)

                await asyncio.sleep(1.0)
                logger.debug(f"Tool click result: {'ok' if clicked else 'not found'} for '{tool_name}'")
                applied.append(f"tool={'ok' if clicked else 'not found'}")

                # Hand the next step a closed drawer. Leaving it open made
                # attach_file's toggle click shut it, and any later step that
                # assumes a clean composer inherits the same trap.
                try:
                    if await self._e._page.locator(
                            'mat-action-list button[role="menuitem"]').first.is_visible(timeout=1000):
                        await self._e._page.keyboard.press("Escape")
                        await asyncio.sleep(0.3)
                except Exception as exc:
                    logger.debug(f"Drawer close after tool select failed: {exc}")

            summary = ", ".join(applied) if applied else "nothing to apply"
            logger.debug(f"apply_settings done: {summary}")
            return {"status": "success", "message": summary}
        except Exception as e:
            logger.debug(f"Apply settings failed: {e}")
            return {"status": "error", "message": str(e)}

    async def discover_capabilities(self):
        """
        Scans Gemini DOM to find available models, thinking levels, and tools.
        All options are read dynamically from the live DOM — nothing is hardcoded.

        Returns the bare results dict, like every other provider — the caller
        (engine_service) is what wraps it in a status envelope. Returning an
        envelope here double-wrapped it on the wire, so both consumers, which
        unwrap once, read models off the inner envelope and always saw none.
        """
        if not self._e.is_running:
            raise RuntimeError("Browser not started")

        logger.debug("Starting discovery scan...")
        results = {
            "models": [],
            "thinking_levels": [],
            "current_model": "Unknown",
            "current_thinking_level": None,
            "main_tools": [],   # ordered list matching Gemini UI (includes "More uploads" / "More tools" markers)
            "sub_tools": {},    # {"More uploads": [...], "More tools": [...]}
            # legacy aliases kept for any callers that still read these
            "tools": [],
            "upload_tools": [],
        }

        try:
            # 1. Discover Models + Thinking Levels
            # Read current model from pill header (.picker-primary-text confirmed in DOM)
            current_model_el = await self._e._page.query_selector(
                'button[data-test-id="bard-mode-menu-button"] .picker-primary-text'
            )
            if current_model_el:
                results["current_model"] = (await current_model_el.inner_text()).strip()

            # Open model menu
            await self._e._page.click('button[data-test-id="bard-mode-menu-button"]')
            # Wait until at least one model option is in the DOM
            try:
                await self._e._page.wait_for_selector(
                    'gem-menu-item[data-test-id^="bard-mode-option-"]', timeout=5000
                )
            except Exception:
                logger.debug("Model menu did not appear.")

            await asyncio.sleep(0.5)

            # Extract model names — text lives in span.label inside gem-menu-item-content
            results["models"] = await self._e._page.evaluate('''() => {
                return Array.from(
                    document.querySelectorAll('gem-menu-item[data-test-id^="bard-mode-option-"]')
                ).map(item => {
                    const label = item.querySelector('span.label');
                    return label ? label.innerText.trim() : '';
                }).filter(t => t.length > 0);
            }''')

            # Read current thinking level from the "Thinking level" menu item sublabel
            results["current_thinking_level"] = await self._e._page.evaluate('''() => {
                const item = document.querySelector('gem-menu-item[value="thinking_level"]');
                if (!item) return null;
                const sub = item.querySelector('.sublabel');
                return sub ? sub.innerText.trim() : null;
            }''')

            # Expand the "Thinking level" sub-menu via JS mouseenter (Playwright hover()
            # fires mouseleave on the parent panel and collapses the whole menu)
            expanded = await self._e._page.evaluate('''() => {
                const item = document.querySelector('gem-menu-item[value="thinking_level"]');
                if (!item) return false;
                item.dispatchEvent(new MouseEvent('mouseenter', {bubbles: true}));
                item.dispatchEvent(new MouseEvent('mouseover',  {bubbles: true}));
                return true;
            }''')

            if expanded:
                await asyncio.sleep(0.8)
                # The sub-menu panel is a sibling div[popover] rendered after the thinking_level item
                results["thinking_levels"] = await self._e._page.evaluate('''() => {
                    const parent = document.querySelector('gem-menu-item[value="thinking_level"]');
                    if (!parent) return [];
                    let el = parent.nextElementSibling;
                    while (el) {
                        if (el.hasAttribute('popover') || el.classList.contains('cdk-overlay-popover')) {
                            return Array.from(el.querySelectorAll('gem-menu-item span.label'))
                                .map(s => s.innerText.trim())
                                .filter(t => t.length > 0);
                        }
                        el = el.nextElementSibling;
                    }
                    return [];
                }''')

            # Close menu
            await self._e._page.keyboard.press("Escape")
            await asyncio.sleep(0.5)

            # 2. Discover Tools (in Gemini UI order)
            # Order: upload items → [More uploads] → ai tools → [More tools]
            logger.debug("Attempting to open Tools drawer...")
            opened = False
            for locator in [
                self._e._page.locator('button[aria-label="Upload & tools"]').first,
                self._e._page.locator('button.toolbox-drawer-button').first,
            ]:
                try:
                    if await locator.is_visible(timeout=1000):
                        await locator.click()
                        opened = True
                        break
                except Exception:
                    pass
            if not opened:
                await self._e._page.evaluate('''() => {
                    const btn = Array.from(document.querySelectorAll('button'))
                                     .find(b => (b.getAttribute("aria-label") || "").toLowerCase().includes("tools")
                                             || b.innerText.includes("Tools"));
                    if (btn) btn.click();
                }''')

            try:
                await self._e._page.wait_for_selector('toolbox-drawer-item', timeout=5000)
            except Exception:
                logger.debug("Tools drawer did not appear.")
            await asyncio.sleep(0.5)

            main_tools: list = []
            sub_tools: dict  = {}

            # ── Step A: upload section base items (Upload files, Add from Drive) ──
            # Photos/Notebooks use .gem-menu-item-label (no .menu-text), so use broad selector
            _UPLOAD_LABEL_JS = '''Array.from(document.querySelectorAll(
                    'mat-action-list button[role="menuitem"]'
                )).map(btn => {
                    const el = btn.querySelector('span.gem-menu-item-label')
                             || btn.querySelector('.menu-text.gem-menu-item-label')
                             || btn.querySelector('.menu-text')
                             || btn.querySelector('.gem-menu-item-label')
                             || btn.querySelector('.mdc-list-item__primary-text');
                    return el ? el.innerText.split("\\n")[0].trim() : '';
                }).filter(t => t.length > 0)'''

            upload_base: list = await self._e._page.evaluate(f'() => ({_UPLOAD_LABEL_JS})')
            main_tools.extend(upload_base)

            # ── Step B: "More uploads" marker + sub-items (Photos, Notebooks) ──
            # After clicking more-upload-button, Photos and Notebooks are added directly
            # to the same mat-action-list — there is no separate .more-uploads-list container.
            has_more_uploads = await self._e._page.evaluate('''() => {
                const btn = document.querySelector('button.more-upload-button');
                return !!(btn && btn.offsetParent !== null);
            }''')
            if has_more_uploads:
                main_tools.append("More uploads")
                try:
                    await self._e._page.click('button.more-upload-button')
                    await asyncio.sleep(2.0)
                    all_upload: list = await self._e._page.evaluate(f'() => ({_UPLOAD_LABEL_JS})')
                    base_set = set(upload_base)
                    sub_tools["More uploads"] = [t for t in all_upload if t not in base_set]
                except Exception as exc:
                    logger.debug(f"More-uploads sub-scan failed: {exc}")

            # ── Step C: base AI tools (Create image, Canvas) — before expanding ──
            ai_base: list = await self._e._page.evaluate('''() => {
                return Array.from(document.querySelectorAll('toolbox-drawer-item'))
                    .map(i => {
                        const el = i.querySelector('.label.gem-menu-item-label')
                                || i.querySelector('.label.gds-label-l')
                                || i.querySelector('.mdc-list-item__primary-text');
                        return el ? el.innerText.split('\\n')[0].trim() : '';
                    }).filter(t => t.length > 0);
            }''')
            main_tools.extend(ai_base)

            # ── Step D: "More tools" marker + sub-items (Create music, Guided learning) ──
            has_more_tools = await self._e._page.evaluate('''() => {
                const btn = document.querySelector('button.more-tools-button');
                return !!(btn && btn.offsetParent !== null);
            }''')
            if has_more_tools:
                main_tools.append("More tools")
                try:
                    await self._e._page.click('button.more-tools-button')
                    await asyncio.sleep(0.5)
                    ai_all: list = await self._e._page.evaluate('''() => {
                        return Array.from(document.querySelectorAll('toolbox-drawer-item'))
                            .map(i => {
                                const el = i.querySelector('.label.gem-menu-item-label')
                                        || i.querySelector('.label.gds-label-l')
                                        || i.querySelector('.mdc-list-item__primary-text');
                                return el ? el.innerText.split('\\n')[0].trim() : '';
                            }).filter(t => t.length > 0);
                    }''')
                    ai_base_set = set(ai_base)
                    sub_tools["More tools"] = [t for t in ai_all if t not in ai_base_set]
                except Exception as exc:
                    logger.debug(f"More-tools sub-scan failed: {exc}")

            await self._e._page.keyboard.press("Escape")
            await asyncio.sleep(0.3)
            gem = await self._gem_menu_scan()
            if gem:
                main_tools, sub_tools, ai_base, upload_base = gem

            results["main_tools"]   = main_tools
            results["sub_tools"]    = sub_tools
            # legacy aliases
            results["tools"]        = ai_base
            results["upload_tools"] = upload_base

            # Close drawer
            await self._e._page.keyboard.press("Escape")
            await asyncio.sleep(0.3)
            await self._e._page.keyboard.press("Escape")

            # Persist discovered capabilities
            try:
                self._e._discovery_cache[self._e._active_service] = {
                    "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "current_model": results["current_model"],
                    "current_thinking_level": results["current_thinking_level"],
                    "available_models": results["models"],
                    "available_thinking_levels": results["thinking_levels"],
                    "available_tools": results["main_tools"],
                    "sub_tools": results["sub_tools"]
                }
                logger.debug(
                    f"Discovery complete. "
                    f"Models: {results['models']}, "
                    f"Thinking: {results['thinking_levels']}, "
                    f"Main tools ({len(results['main_tools'])}): {results['main_tools']}, "
                    f"Sub-menus: {results['sub_tools']}"
                )
            except Exception as e:
                logger.debug(f"Failed to save discovery: {e}")

            return results

        except Exception as e:
            logger.debug(f"Discovery failed: {e}")
            raise

    async def download_images(self, save_dir, naming_cfg, extra_meta=None):
        """
        Downloads images from the last response and enriches metadata.
        naming_cfg: {prefix, padding, start, track_last}
        extra_meta: {prompt, url, upload_path}
        """
        if not self._e.is_running:
            raise Exception("Browser Engine not started")

        os.makedirs(save_dir, exist_ok=True)

        # 1. Identify images in last response using top-level filtering (matches success monitor)
        last_resp_handle = await self._e._page.evaluate_handle('''() => {
            const allResps = Array.from(document.querySelectorAll('section[data-test-id=model-response], model-response, structured-content-container.model-response-text, message-content'));
            const responses = allResps.filter(el => !allResps.some(parent => parent !== el && parent.contains(el)));
            return responses.length > 0 ? responses[responses.length - 1] : null;
        }''')
        last_response = last_resp_handle.as_element()
        if not last_response:
            return {"status": "error", "message": "No response found to download from."}

        valid_imgs = []
        valid_img_srcs = []   # parallel to valid_imgs: normalized src for re-location in the loop
        for retry in range(20):  # 20 * 0.5s = 10s max
            imgs = await last_response.query_selector_all('[data-testid=image-media-container] img, single-image img, img.generated-image, .generated-image img, .image-container img, img[alt*="generated" i], img[src^="blob:"]')
            if not imgs:
                imgs = await last_response.query_selector_all('img')
            valid_imgs = []
            valid_img_srcs = []
            seen_positions = []
            seen_srcs = set()
            for img in imgs:
                # Use evaluate to get complete, naturalWidth and boundingClientRect info
                # so it works robustly in minimized/background/headless states
                img_info = await img.evaluate('''el => {
                    const rect = el.getBoundingClientRect();
                    return {
                        width: rect.width, height: rect.height,
                        x: rect.left + window.scrollX, y: rect.top + window.scrollY,
                        complete: el.complete, naturalW: el.naturalWidth,
                        visible: el.offsetWidth > 0 || el.offsetHeight > 0 || (el.complete && el.naturalWidth > 50)
                    };
                }''')

                if not img_info.get("visible"):
                    continue

                # Check dimensions
                w = img_info.get("width", 0)
                natural_w = img_info.get("naturalW", 0)

                src = await img.get_attribute('src')
                src = src.strip() if src else ""

                # We want large images (e.g. width > 250 or naturalWidth > 250)
                # and must ensure a valid src is present and the image has loaded (naturalWidth > 50)
                if src and (natural_w > 250 or (w > 250 and natural_w > 50)):
                    cx = img_info.get("x", 0) + w / 2
                    cy = img_info.get("y", 0) + img_info.get("height", 0) / 2

                    norm_src = src
                    if "googleusercontent.com" in src and "=" in src:
                        norm_src = src.split("=")[0]

                    is_dup = False
                    if norm_src and not norm_src.startswith("data:"):
                        if norm_src in seen_srcs:
                            is_dup = True

                    if not is_dup:
                        for sx, sy, scx, scy in seen_positions:
                            if (abs(img_info.get("x", 0) - sx) < 15 and abs(img_info.get("y", 0) - sy) < 15) or \
                               (abs(cx - scx) < 15 and abs(cy - scy) < 15):
                                is_dup = True
                                break

                    logger.debug(f"IMG-DETECTION: src={src[:60]}, w={w:.1f}, natural_w={natural_w}, dup={is_dup}")

                    if not is_dup:
                        valid_imgs.append(img)
                        valid_img_srcs.append(norm_src)
                        seen_positions.append((img_info.get("x", 0), img_info.get("y", 0), cx, cy))
                        if norm_src and not norm_src.startswith("data:"):
                            seen_srcs.add(norm_src)

            if valid_imgs:
                break
            await asyncio.sleep(0.5)

        if not valid_imgs:
            return {"status": "ignored", "message": "No valid large images found."}

        logger.debug(f"Downloading {len(valid_imgs)} images...")

        prefix = naming_cfg.get("prefix", "")
        padding = naming_cfg.get("padding", 2)
        start_idx = naming_cfg.get("start", 1)

        # Naming policy is the caller's, never the engine's: it arrives in
        # naming_cfg. Default False leaves the caller's start number alone
        # unless it collides.
        track_last = naming_cfg.get("track_last", False)

        def _next_free(idx):
            return resolve_next_number(save_dir, prefix, padding, idx, track_last)

        from PIL import Image
        import io
        import hashlib
        seen_hashes = set()

        def get_image_ahash(path):
            try:
                with Image.open(path) as img:
                    small = img.resize((8, 8), Image.Resampling.BILINEAR).convert('L')
                    try:
                        pixels = list(small.getdata())
                    except Exception:
                        pixels = list(small.get_flattened_data())
                    avg = sum(pixels) / 64.0
                    bits = ''.join(['1' if p >= avg else '0' for p in pixels])
                    return int(bits, 2)
            except Exception as e:
                logger.debug(f"Failed to calculate aHash: {e}")
                return None

        def _is_low_res(path):
            # ponytail: was "file < 1.5MB", a proxy for full resolution that broke when
            # Gemini (2026-12) started serving ~1MP originals at ~0.9MB. Pixels are the
            # real criterion; previews/placeholders are well under 1000px on the long side.
            try:
                with Image.open(path) as im:
                    return max(im.size) < 1000
            except Exception:
                return True

        dl_count = 0
        saved_paths = []

        for idx in range(len(valid_imgs)):
            try:
                # ── STEP 1: Wait for image to fully load & render ──
                img_ready = False
                img = None
                img_info = {}
                for _load_wait in range(20):  # 20 * 0.5s = 10s max
                    # Dynamically re-locate the image to avoid stale element (Element is not attached to the DOM)
                    try:
                        last_resp_handle = await self._e._page.evaluate_handle('''() => {
                            const allResps = Array.from(document.querySelectorAll('section[data-test-id=model-response], model-response, structured-content-container.model-response-text, message-content'));
                            const responses = allResps.filter(el => !allResps.some(parent => parent !== el && parent.contains(el)));
                            return responses.length > 0 ? responses[responses.length - 1] : null;
                        }''')
                        last_response = last_resp_handle.as_element()
                        if last_response:
                            imgs = await last_response.query_selector_all('[data-testid=image-media-container] img, single-image img, img.generated-image, .generated-image img, .image-container img, img[alt*="generated" i], img[src^="blob:"]')
                            if not imgs:
                                imgs = await last_response.query_selector_all('img')
                            # Re-locate the exact deduped image by matching its normalized src, NOT by raw
                            # list index. The raw `imgs` list still contains duplicate <img> elements that
                            # were filtered out during collection; indexing into it by position can grab a
                            # duplicate (downloading the same picture twice while skipping another).
                            target_src = valid_img_srcs[idx] if idx < len(valid_img_srcs) else None
                            if target_src and not target_src.startswith("data:"):
                                for cand in imgs:
                                    cand_src = await cand.get_attribute('src')
                                    cand_src = cand_src.strip() if cand_src else ""
                                    if "googleusercontent.com" in cand_src and "=" in cand_src:
                                        cand_src = cand_src.split("=")[0]
                                    if cand_src == target_src:
                                        img = cand
                                        break
                            if img is None and idx < len(imgs):
                                # Fallback: src changed/unavailable — fall back to positional index.
                                img = imgs[idx]
                    except Exception as re_locate_err:
                        logger.debug(f"DL-DIAG: Error re-locating image at index {idx}: {re_locate_err}")

                    if img is None:
                        await asyncio.sleep(0.5)
                        continue

                    img_info = await img.evaluate('''el => {
                        const rect = el.getBoundingClientRect();
                        return {
                            width: rect.width, height: rect.height,
                            complete: el.complete, naturalW: el.naturalWidth
                        };
                    }''')
                    # Support minimized/background windows where getBoundingClientRect() returns 0, but complete and naturalW are valid
                    if (img_info.get("height", 0) > 50 and img_info.get("width", 0) > 50) or (img_info.get("complete") and img_info.get("naturalW", 0) > 50):
                        img_ready = True
                        break
                    await asyncio.sleep(0.5)

                if not img_ready or img is None:
                    h_val = img_info.get('height') if img else None
                    w_val = img_info.get('width') if img else None
                    comp_val = img_info.get('complete') if img else None
                    nat_val = img_info.get('naturalW') if img else None
                    logger.debug(f"DL-DIAG: Image not ready after 10s (h={h_val}, w={w_val}, complete={comp_val}, naturalW={nat_val}). Skipping.")
                    continue

                # ── STEP 1b: Scroll & Viewport Verification ──
                await img.evaluate('el => el.scrollIntoView({behavior: "instant", block: "center"})')
                await asyncio.sleep(0.5)

                viewport_info = await img.evaluate('''el => {
                    const rect = el.getBoundingClientRect();
                    return {
                        inViewport: rect.width > 0 && rect.height > 0 &&
                                    rect.top >= 0 && rect.left >= 0 &&
                                    rect.bottom <= window.innerHeight && rect.right <= window.innerWidth,
                        imgRect: {t: Math.round(rect.top), l: Math.round(rect.left),
                                  b: Math.round(rect.bottom), r: Math.round(rect.right)},
                        windowSize: {w: window.innerWidth, h: window.innerHeight}
                    };
                }''')
                logger.debug(f"DL-DIAG: viewport={viewport_info}")

                if not viewport_info.get("inViewport"):
                    await self._e._page.evaluate('window.scrollTo(0, document.body.scrollHeight)')
                    await asyncio.sleep(0.3)
                    await img.evaluate('el => el.scrollIntoView({behavior: "instant", block: "center"})')
                    await asyncio.sleep(0.5)

                # ── STEP 2: Click image to open lightbox/dialog ──
                await img.click(force=True)
                await asyncio.sleep(1.5)

                # ── STEP 3: Diagnose what dialog opened ──
                dialog_diag = await self._e._page.evaluate('''(imgEl) => {
                    const result = {dialogFound: false, dialogType: "none", dlBtnFound: false,
                                    dlBtnInfo: null, allButtons: [], dialogClasses: ""};

                    // Check for mat-dialog (Pro editing dialog or standard preview)
                    const dialog = document.querySelector('mat-dialog-container');
                    if (dialog) {
                        result.dialogFound = true;
                        const content = dialog.querySelector('mat-dialog-content');
                        result.dialogClasses = content ? content.className : dialog.className;

                        if (content && content.className.includes('trusted-image-dialog')) {
                            result.dialogType = "pro_editing";
                        } else {
                            result.dialogType = "standard";
                        }

                        // Check for dialog image (high-res)
                        const dialogImg = dialog.querySelector('img[data-test-id="trusted-image"], img.generated-image');
                        if (dialogImg) {
                            result.dialogImgSrc = dialogImg.src ? dialogImg.src.substring(0, 80) : "none";
                        }
                    }

                    // Check for cdk-overlay (Angular Material overlay)
                    const overlay = document.querySelector('.cdk-overlay-container .cdk-overlay-pane');
                    if (overlay && !result.dialogFound) {
                        result.dialogFound = true;
                        result.dialogType = "cdk_overlay";
                        result.dialogClasses = overlay.className;
                    }

                    // Scope search for download buttons
                    const searchScope = dialog || overlay || (imgEl ? imgEl.closest('single-image') || imgEl.closest('.image-container') || imgEl.parentElement : document);

                    // Scan mat-icon elements inside the scoped container
                    const matIcons = Array.from(searchScope.querySelectorAll('mat-icon'));
                    const dlIcons = matIcons.filter(i => {
                        const name = i.getAttribute('data-mat-icon-name') || '';
                        const font = i.getAttribute('fonticon') || '';
                        return name === 'download' || font === 'download';
                    });

                    if (dlIcons.length > 0) {
                        result.dlBtnFound = true;
                        const icon = dlIcons[0];
                        const parentBtn = icon.closest('button');
                        result.dlBtnInfo = {
                            tagName: parentBtn ? 'button' : icon.tagName,
                            visible: parentBtn ? (parentBtn.offsetParent !== null) : (icon.offsetParent !== null),
                            disabled: parentBtn ? parentBtn.disabled : false,
                            ariaLabel: parentBtn ? (parentBtn.ariaLabel || '') : '',
                            iconName: icon.getAttribute('data-mat-icon-name') || '',
                            fonticon: icon.getAttribute('fonticon') || '',
                            classes: parentBtn ? parentBtn.className.substring(0, 120) : ''
                        };
                    }

                    // Fallback: scan buttons for Download text in scoped container
                    if (!result.dlBtnFound) {
                        const textBtn = Array.from(searchScope.querySelectorAll('button'))
                            .find(x => (x.ariaLabel || '').toLowerCase().includes('download') ||
                                       (x.title || '').toLowerCase().includes('download') ||
                                       x.innerText.toLowerCase().includes('download'));
                        if (textBtn) {
                            result.dlBtnFound = true;
                            result.dlBtnInfo = {
                                tagName: 'button', visible: textBtn.offsetParent !== null,
                                disabled: textBtn.disabled,
                                ariaLabel: textBtn.ariaLabel || '',
                                innerText: textBtn.innerText.substring(0, 50),
                                classes: textBtn.className.substring(0, 120)
                            };
                        }
                    }

                    // Collect summary of ALL buttons in search scope for debugging
                    const btns = Array.from(searchScope.querySelectorAll('button'));
                    result.allButtons = btns.slice(0, 15).map(b => ({
                        ariaLabel: (b.ariaLabel || '').substring(0, 40),
                        text: b.innerText.substring(0, 30).replace(/\\n/g, ' '),
                        icon: (() => {
                            const mi = b.querySelector('mat-icon');
                            if (!mi) return '';
                            return mi.getAttribute('data-mat-icon-name') ||
                                   mi.getAttribute('fonticon') ||
                                   mi.innerText.substring(0, 20);
                        })(),
                        visible: b.offsetParent !== null,
                        disabled: b.disabled
                    }));

                    return result;
                }''', img)
                logger.debug(f"DL-DIAG: dialog={dialog_diag}")

                # ── STEP 4: Wait for Download button if not yet visible ──
                dl_btn_found = dialog_diag.get("dlBtnFound", False)

                # 2026-12 redesign: the lightbox is an image editor whose Download
                # lives in its "More options" menu, rendered in an overlay outside
                # mat-dialog-container. Open it with a trusted click.
                menu_dl = ('.cdk-overlay-pane button:has(mat-icon[fonticon="download"]):visible, '
                           '[role="menuitem"]:has-text("Download"):visible')
                if not dl_btn_found:
                    try:
                        # The image click may or may not open the editor dialog; when it
                        # does not, the image's own overflow button has the same menu.
                        more = self._e._page.locator(
                            'mat-dialog-container button[aria-label="More options"]').first
                        # is_visible() never waits; the dialog can open a beat late,
                        # covering the image's own button, so really wait for it.
                        try:
                            await more.wait_for(state="visible", timeout=4000)
                        except Exception:
                            more = (await img.evaluate_handle(
                                """el => el.closest('single-image, section[data-test-id=model-response]')
                                         ?.querySelector('button[aria-label="More options"]')""")
                                    ).as_element()
                        if more:
                            try:
                                await more.click(timeout=3000, force=True)
                                await self._e._page.locator(menu_dl).first.wait_for(timeout=2000)
                            except Exception:
                                # Proven live: a plain JS click opens this menu.
                                await more.evaluate('b => b.click()')
                                await self._e._page.locator(menu_dl).first.wait_for(timeout=4000)
                            dl_btn_found = True
                    except Exception as exc:
                        logger.info(f"download: More-options menu path failed: {exc}")

                if not dl_btn_found:
                    # Poll for the button (dialog might still be animating)
                    for _wait in range(12):  # 12 * 0.5s = 6s max
                        dl_btn_found = await self._e._page.evaluate('''(imgEl) => {
                            const dialog = document.querySelector('mat-dialog-container');
                            const overlay = document.querySelector('.cdk-overlay-container .cdk-overlay-pane');
                            const searchScope = dialog || overlay || (imgEl ? imgEl.closest('single-image') || imgEl.closest('.image-container') || imgEl.parentElement : document);

                            const matIcon = searchScope.querySelector('mat-icon[data-mat-icon-name="download"]');
                            if (matIcon) return true;
                            const fontIcon = searchScope.querySelector('mat-icon[fonticon="download"]');
                            if (fontIcon) return true;
                            const btn = Array.from(searchScope.querySelectorAll('button'))
                                         .find(x => (x.ariaLabel || '').toLowerCase().includes('download') ||
                                                   (x.title || '').toLowerCase().includes('download') ||
                                                   x.innerText.toLowerCase().includes('download'));
                            if (btn) return true;
                            return false;
                        }''', img)
                        if dl_btn_found:
                            logger.debug(f"DL-DIAG: button appeared after {(_wait+1)*0.5:.1f}s polling")
                            break
                        await asyncio.sleep(0.5)

                # ── STEP 5: Execute download (button path or blob fallback) ──
                if not dl_btn_found:
                    logger.debug("DL-DIAG: No download button found after polling. Using canvas extraction.")
                    # Wait for the dialog's high-res image to fully load before drawing to canvas.
                    # The dialog img (trusted-image) loads asynchronously after the dialog opens.
                    # We poll until naturalWidth > 512 (full-res), up to 10s.
                    for _hires_wait in range(20):  # 20 * 0.5s = 10s max
                        hires_nw = await self._e._page.evaluate('''() => {
                            const dialogImg = document.querySelector('img[data-test-id="trusted-image"]') ||
                                              document.querySelector('mat-dialog-container img.generated-image') ||
                                              document.querySelector('mat-dialog-container img');
                            return dialogImg ? dialogImg.naturalWidth : 0;
                        }''')
                        if hires_nw > 512:
                            logger.debug(f"DL-DIAG: Dialog hi-res image ready (naturalWidth={hires_nw}) after {_hires_wait * 0.5:.1f}s.")
                            break
                        logger.debug(f"DL-DIAG: Waiting for dialog hi-res image... (naturalWidth={hires_nw}, attempt {_hires_wait+1}/20)")
                        await asyncio.sleep(0.5)
                    else:
                        logger.debug("DL-DIAG: Dialog hi-res image did not load after 10s. Aborting canvas extraction.")
                        await self._e._page.keyboard.press("Escape")
                        await asyncio.sleep(0.5)
                        continue

                    # Extract image pixels directly via canvas while dialog is still open
                    img_bytes = await self._e._page.evaluate('''async (imgEl) => {
                        try {
                            const dialogImg = document.querySelector('img[data-test-id="trusted-image"]') ||
                                              document.querySelector('mat-dialog-container img.generated-image') ||
                                              document.querySelector('mat-dialog-container img') ||
                                              imgEl;
                            if (!dialogImg || !dialogImg.naturalWidth) return null;

                            const canvas = document.createElement('canvas');
                            canvas.width = dialogImg.naturalWidth;
                            canvas.height = dialogImg.naturalHeight;
                            const ctx = canvas.getContext('2d');
                            ctx.drawImage(dialogImg, 0, 0);

                            const blob = await new Promise(r => canvas.toBlob(r, 'image/png'));
                            if (!blob) return null;
                            const buf = await blob.arrayBuffer();
                            return Array.from(new Uint8Array(buf));
                        } catch(e) {
                            return null;
                        }
                    }''', img)

                    await self._e._page.keyboard.press("Escape")
                    await asyncio.sleep(0.5)

                    if img_bytes:
                        start_idx = _next_free(start_idx)
                        save_name = f"{prefix}{str(start_idx).zfill(padding)}.png"
                        save_path = os.path.join(save_dir, save_name)

                        raw = bytes(img_bytes)
                        logger.debug(f"DL-DIAG: Canvas extracted {len(raw)} bytes ({len(raw)/1024:.0f}KB)")
                        with Image.open(io.BytesIO(raw)) as pil_img:
                            save_with_metadata(pil_img, pil_img, save_path, extra_meta=extra_meta)

                        # Size validation: file must be >= 1.5MB, else the dialog hi-res img wasn't ready.
                        file_sz = os.path.getsize(save_path)
                        if _is_low_res(save_path):
                            logger.info(f"discarded {save_name}: canvas result is low-res (long side < 1000px, {file_sz/1024:.0f}KB)")
                            try:
                                os.remove(save_path)
                            except Exception as rm_err:
                                logger.debug(f"Failed to delete small file: {rm_err}")
                            continue

                        # Check PIL average hash to prevent duplicate saving (robust to scaling/canvas rescue)
                        is_pixel_dup = False
                        new_ahash = get_image_ahash(save_path)
                        if new_ahash is not None:
                            for old_ahash in seen_hashes:
                                distance = bin(new_ahash ^ old_ahash).count('1')
                                if distance <= 3:
                                    logger.info(f"discarded {save_name}: duplicate of an image already saved this round (aHash distance {distance})")
                                    try:
                                        os.remove(save_path)
                                    except Exception as rm_err:
                                        logger.debug(f"Failed to remove duplicate file: {rm_err}")
                                    is_pixel_dup = True
                                    break
                            if not is_pixel_dup:
                                seen_hashes.add(new_ahash)

                        if is_pixel_dup:
                            continue

                        saved_paths.append(save_path)
                        start_idx += 1
                        dl_count += 1
                        logger.info(f"saved {save_name} ({file_sz/1024:.0f}KB, canvas fallback) -> {save_path}")
                        continue
                    else:
                        logger.debug("DL-DIAG: Canvas extraction returned null. Skipping.")
                        await self._e._page.keyboard.press("Escape")
                        continue

                # ── Button-based download path using Playwright expect_download ──────────────
                try:
                    logger.debug("DL-DIAG: Triggering download and waiting for Playwright download event...")
                    # A JS btn.click() inside evaluate() carries no user activation, so Chromium
                    # can silently block the programmatic download and the event never fires.
                    # Use a real Playwright click (trusted input via CDP) instead.
                    async with self._e._page.expect_download(timeout=120000) as download_info:
                        try:
                            await self._e._page.locator(
                                # Gemini renamed this label "Download full-sized" -> "full size";
                                # substring match survives both and future wording drift.
                                'mat-dialog-container button[aria-label*="Download full" i], '
                                '.cdk-overlay-container .cdk-overlay-pane button[aria-label*="Download full" i], '
                                '.cdk-overlay-pane button:has(mat-icon[fonticon="download"]):visible, '
                                '[role="menuitem"]:has-text("Download"):visible'
                            ).first.click(timeout=5000)
                        except Exception as primary_click_err:
                            logger.debug(f"DL-DIAG: Primary download-button click failed ({primary_click_err}), resolving via handle...")
                            btn_handle = await self._e._page.evaluate_handle('''() => {
                                const dialog = document.querySelector('mat-dialog-container');
                                const overlay = document.querySelector('.cdk-overlay-container .cdk-overlay-pane');
                                const scope = dialog || overlay || document;

                                // Label drifted "full-sized" -> "full size"; substring match covers both
                                let btn = scope.querySelector('button[aria-label*="Download full" i]');
                                if (!btn) {
                                    // Fallback: closest button to a download mat-icon
                                    const icon = scope.querySelector(
                                        'mat-icon[data-mat-icon-name="download"], mat-icon[fonticon="download"]');
                                    if (icon) btn = icon.closest('button') || icon;
                                }
                                if (!btn) {
                                    btn = Array.from(scope.querySelectorAll('button'))
                                        .find(x => (x.ariaLabel || '').toLowerCase().includes('download') ||
                                                   x.innerText.toLowerCase().includes('download'));
                                }
                                return btn || null;
                            }''')
                            btn_el = btn_handle.as_element()
                            if btn_el is None:
                                logger.debug("DL-DIAG: click_result=not_found")
                                raise Exception("Download button vanished between detection and click")
                            await btn_el.click()

                    download = await download_info.value

                    # Determine save filename
                    start_idx = _next_free(start_idx)
                    save_name = f"{prefix}{str(start_idx).zfill(padding)}.png"
                    save_path = os.path.join(save_dir, save_name)

                    await download.save_as(save_path)
                    logger.debug(f"DL-DIAG: Native download completed and saved directly: {save_path}")

                    # Read original image into memory to avoid Windows file lock issues when saving metadata
                    with open(save_path, "rb") as f:
                        img_data = f.read()

                    with Image.open(io.BytesIO(img_data)) as original_img:
                        save_with_metadata(original_img, original_img, save_path, extra_meta=extra_meta)

                except Exception as dl_err:
                    logger.debug(f"DL-DIAG: Native download failed: {dl_err}")
                    raise dl_err

                # Size validation: saved file must be >= 1.5MB
                file_sz = os.path.getsize(save_path)
                if _is_low_res(save_path):
                    logger.info(f"discarded {save_name}: downloaded image is low-res (long side < 1000px, {file_sz/1024:.0f}KB)")
                    try:
                        os.remove(save_path)
                    except Exception:
                        pass
                    await self._e._page.keyboard.press("Escape")
                    await asyncio.sleep(1.0)
                    continue

                # Check PIL average hash to prevent duplicate saving
                is_pixel_dup = False
                new_ahash = get_image_ahash(save_path)
                if new_ahash is not None:
                    for old_ahash in seen_hashes:
                        distance = bin(new_ahash ^ old_ahash).count('1')
                        if distance <= 3:
                            logger.info(f"discarded {save_name}: duplicate of an image already saved this round (aHash distance {distance})")
                            try:
                                os.remove(save_path)
                            except Exception:
                                pass
                            is_pixel_dup = True
                            break
                    if not is_pixel_dup:
                        seen_hashes.add(new_ahash)

                if is_pixel_dup:
                    await self._e._page.keyboard.press("Escape")
                    await asyncio.sleep(1.0)
                    continue

                saved_paths.append(save_path)
                start_idx += 1
                dl_count += 1
                logger.info(f"saved {save_name} ({file_sz/1024:.0f}KB, native download) -> {save_path}")

                await self._e._page.keyboard.press("Escape")
                await asyncio.sleep(1.0)
            except Exception as e:
                logger.debug(f"Download skip: {e}")
                # Blob rescue: the dialog image src is a blob: URL containing the full-res image.
                # fetch(blobUrl) gives us the ORIGINAL bytes without canvas re-encoding loss.
                # Blob URLs are revoked when the dialog closes — must extract before pressing Escape.
                try:
                    logger.debug("DL-DIAG: Attempting blob fetch rescue (dialog still open)...")
                    img_data = await self._e._page.evaluate('''async (imgEl) => {
                        try {
                            const dialogImg = document.querySelector('img[data-test-id="trusted-image"]') ||
                                              document.querySelector('mat-dialog-container img.generated-image') ||
                                              document.querySelector('mat-dialog-container img') ||
                                              imgEl;
                            if (!dialogImg) return {error: 'no_img'};
                            const src = dialogImg.src || '';
                            const nw = dialogImg.naturalWidth || 0;
                            const nh = dialogImg.naturalHeight || 0;
                            if (!src) return {error: 'no_src', nw, nh};

                            let fetchError = null;

                            // Strategy A: fetch the blob URL directly (lossless, original bytes)
                            if (src.startsWith('blob:')) {
                                try {
                                    const resp = await fetch(src);
                                    const buf = await resp.arrayBuffer();
                                    return {bytes: Array.from(new Uint8Array(buf)), nw, nh, method: 'blob_fetch'};
                                } catch (fetchErr) {
                                    fetchError = String(fetchErr);
                                    // Blob may have been revoked — fall through to canvas
                                }
                            }

                            // Strategy B: canvas fallback (only if blob fetch failed)
                            if (!nw) return {error: `not_loaded (fetch_err: ${fetchError})`, nw, nh};
                            const canvas = document.createElement('canvas');
                            canvas.width = nw;
                            canvas.height = nh;
                            const ctx = canvas.getContext('2d');
                            ctx.drawImage(dialogImg, 0, 0);
                            const blob = await new Promise(r => canvas.toBlob(r, 'image/png'));
                            if (!blob) return {error: `canvas_null (fetch_err: ${fetchError})`, nw, nh};
                            const buf2 = await blob.arrayBuffer();
                            return {bytes: Array.from(new Uint8Array(buf2)), nw, nh, method: 'canvas', fetch_error: fetchError};
                        } catch(e) {
                            return {error: String(e)};
                        }
                    }''', img)

                    # Close dialog after extraction
                    await self._e._page.keyboard.press("Escape")
                    await asyncio.sleep(0.5)

                    if img_data and img_data.get('bytes'):
                        nw = img_data.get('nw', 0)
                        method = img_data.get('method', 'unknown')
                        raw = bytes(img_data['bytes'])
                        fetch_err = img_data.get('fetch_error')
                        if fetch_err:
                            logger.debug(f"DL-DIAG: Blob fetch failed with error: {fetch_err}")
                        logger.debug(f"DL-DIAG: Rescued {len(raw)} bytes ({len(raw)/1024:.0f}KB) via {method}, naturalWidth={nw}")
                        if len(raw) < 1536 * 1024:
                            # Blob rescue is intentionally ungated (better a low-res image than none),
                            # but degraded saves must be visible in the log.
                            logger.debug(f"DL-DIAG: WARNING blob rescue below 1.5MB standard ({len(raw)/1024:.0f}KB) — likely on-screen preview, not full-res.")

                        # Reject if the image dimensions are too small (indicates a thumbnail)
                        if nw < 512:
                            logger.debug(f"DL-DIAG: Image too small (naturalWidth={nw} < 512). Likely a thumbnail. Skipping.")
                            continue

                        start_idx = _next_free(start_idx)
                        save_name = f"{prefix}{str(start_idx).zfill(padding)}.png"
                        save_path = os.path.join(save_dir, save_name)

                        with Image.open(io.BytesIO(raw)) as pil_img:
                            save_with_metadata(pil_img, pil_img, save_path, extra_meta=extra_meta)

                        # Duplicate check via perceptual hash
                        is_pixel_dup = False
                        new_ahash = get_image_ahash(save_path)
                        if new_ahash is not None:
                            for old_ahash in seen_hashes:
                                distance = bin(new_ahash ^ old_ahash).count('1')
                                if distance <= 3:
                                    logger.info(f"discarded {save_name}: duplicate of an image already saved this round (aHash distance {distance})")
                                    try:
                                        os.remove(save_path)
                                    except Exception:
                                        pass
                                    is_pixel_dup = True
                                    break
                            if not is_pixel_dup:
                                seen_hashes.add(new_ahash)

                        if is_pixel_dup:
                            continue

                        saved_paths.append(save_path)
                        start_idx += 1
                        dl_count += 1
                        logger.info(f"saved {save_name} ({len(raw)/1024:.0f}KB, blob rescue) -> {save_path}")
                    else:
                        err = img_data.get('error', 'unknown') if img_data else 'null_response'
                        logger.debug(f"DL-DIAG: Blob rescue failed: {err}")
                except Exception as fallback_err:
                    logger.debug(f"Blob rescue exception: {fallback_err}")
                    try:
                        await self._e._page.keyboard.press("Escape")
                    except:
                        pass

        await self._dismiss_overlays()

        if dl_count == 0:
            return {"status": "ignored", "message": "Images detected but all downloads failed.", "saved_paths": []}

        return {
            "status": "success",
            "count": dl_count,
            "next_start": start_idx,
            "saved_paths": saved_paths
        }

    async def delete_history(self, range_name: str = "Last hour"):
        """
        Navigates to the Gemini Activity page and deletes activity based on the specified range.
        range_name: 'Last hour', 'Last day', 'Always'
        """
        if not self._e.is_running:
            raise Exception("Browser Engine not started")

        logger.debug(f"Initiating history deletion: {range_name}")

        try:
            # 1. Direct navigation to the Gemini activity page
            await self._e.navigate("https://myactivity.google.com/product/gemini?utm_source=gemini")
            await asyncio.sleep(2.0)

            # --- [NEW] Pre-deletion: Handle initial warnings, tours, or banners ---
            # These can block the 'Delete' button or other interactions
            pre_dismiss_selectors = [
                'button:has-text("Dismiss")',
                'button:has-text("Got it")',
                'button[aria-label="Dismiss"]',
                '.xPkBGb:has-text("Dismiss")',  # Specific selector for "Safer with Google" banner
                'div[role="dialog"] button:has-text("OK")'
            ]

            # Attempt to clear up to 2 distinct banners/popups
            for _ in range(2):
                dismiss_found = False
                for selector in pre_dismiss_selectors:
                    btn = self._e._page.locator(selector).first
                    if await btn.is_visible():
                        btn_text = await btn.inner_text() or selector
                        logger.debug(f"Pre-deletion: Dismissing blocker ({btn_text})...")
                        await btn.click()
                        await asyncio.sleep(1.0)
                        dismiss_found = True
                        break  # Check for next banner if any
                if not dismiss_found:
                    break

            # 2. Find and click the 'Delete' button
            delete_btn = self._e._page.locator('button[aria-label="Delete"]').first
            if not await delete_btn.is_visible():
                logger.debug("Delete button not visible. Trying to scroll or force dismiss any overlays...")
                await self._e._page.mouse.click(10, 10)  # Click corner to lose focus/dismiss lightboxes
                await self._e._page.keyboard.press("PageDown")
                await asyncio.sleep(1.0)
                if not await delete_btn.is_visible():
                    logger.debug("Delete button still not visible on activity page.")
                    # Final attempt: click by coordinates if possible or log failure
                    return {"status": "error", "message": "Delete button not visible"}

            await delete_btn.click()
            await asyncio.sleep(1.0)

            # 3. Select the range option
            # Map user-friendly names to selectors/text
            range_map = {
                "Last hour": "Last hour",
                "Last day": "Last day",
                "All time": "Always"
            }
            target_text = range_map.get(range_name, "Last hour")

            # Use a more flexible locator to handle 'Always' vs 'All time' variants
            if range_name == "All time":
                logger.debug("Searching for 'Always' or 'All time' option...")
                option = self._e._page.locator('li[role="menuitem"]').filter(has_text=re.compile(r"^(Always|All time)$", re.I)).first
            else:
                option = self._e._page.locator(f'li[role="menuitem"]:has-text("{target_text}")')

            if not await option.is_visible():
                return {"status": "error", "message": f"Option '{target_text}' not found"}

            await option.click()
            await asyncio.sleep(2.0)

            # 4. Handle Confirmation or "Got it" dialogs
            # These can appear for "Always" range or as a one-time warning/info
            # The USER reported: "Confirm that you would like to delete the following activity -> delete or close"
            dialog_selectors = [
                'button:has-text("Delete")',
                'button:has-text("Got it")',
                'button:has-text("Confirm")',
                'button.VfPpkd-LgbsSe:has-text("Delete")',
                'button.VfPpkd-LgbsSe:has-text("Got it")',
                'button:has-text("Close")'
            ]

            logger.debug("Checking for post-selection dialogs...")
            for _ in range(4):
                dialog_handled = False

                modal = self._e._page.locator('div.llhEMd, div.VfPpkd-Sx9N0d').first
                if await modal.is_visible():
                    # Case 1: Detect "No activity" text inside modal
                    no_activity_text = modal.locator('text="You have no selected activity"').first
                    if await no_activity_text.is_visible():
                        close_btn = modal.locator('button:has-text("Close"), button:has-text("Got it")').first
                        if await close_btn.is_visible():
                            logger.debug("Gemini Activity: No activity found to delete. Closing...")
                            await close_btn.click(force=True)
                            await asyncio.sleep(1.0)
                            return {"status": "success", "message": "No activity to delete"}

                    # Case 2: Detect "Delete" button inside modal
                    modal_delete_btn = modal.locator('button:has-text("Delete"), button[jsname="nUV0Pd"]').first
                    if await modal_delete_btn.is_visible():
                        logger.debug("Gemini Activity: Deleting confirmed items...")
                        await modal_delete_btn.click(force=True)
                        await asyncio.sleep(2.0)
                        dialog_handled = True
                        continue

                    # Generic "Got it" or "OK" inside modal
                    modal_got_it_btn = modal.locator('button:has-text("Got it"), button:has-text("OK")').first
                    if await modal_got_it_btn.is_visible():
                        await modal_got_it_btn.click(force=True)
                        await asyncio.sleep(1.0)
                        dialog_handled = True
                        continue

                # Fallback to general selectors if modal check didn't catch it
                for selector in dialog_selectors:
                    btn = self._e._page.locator(selector).first
                    if await btn.is_visible():
                        btn_text = await btn.inner_text() or selector
                        await btn.click(force=True)
                        await asyncio.sleep(1.5)
                        dialog_handled = True
                        break

                if not dialog_handled:
                    break

            # 5. Monitor Snackbar Feedback
            logger.debug("Monitoring for snackbar feedback...")
            # Locator for snackbar/alert
            snackbar = self._e._page.locator('[role="alert"], [role="status"]').first

            # Monitoring loop for snackbar messages
            for _ in range(10):  # 10 seconds timeout
                if await snackbar.is_visible():
                    msg = await snackbar.inner_text()
                    if msg:
                        flat_msg = " ".join(msg.strip().split())
                        logger.debug(f"Gemini Activity: {flat_msg}")

                        # Stop if we see a completion message
                        if any(x in flat_msg.lower() for x in ["deleted", "complete", "removed"]):
                            break
                await asyncio.sleep(1.0)

            return {"status": "success", "message": f"History deletion ({range_name}) completed."}

        except Exception as e:
            logger.debug(f"Error during history deletion: {e}")
            return {"status": "error", "message": str(e)}

    async def get_account_info(self):
        """Checks the browser's top-right login status via DOM selectors.
        Returns a dict: {logged_in: bool, account_id: str|None, status: str}
        Based on the proven check_signin.py reference pattern.
        """
        if not self._e.is_running:
            raise Exception("Browser Engine not started")

        # 1. Cookie check — a fast NEGATIVE only. Session cookies survive in the jar
        # long after Google invalidates them server-side, so their presence proves
        # nothing; treating it as proof once reported a signed-out profile as
        # logged in for a whole evening, and every attach_file failed behind it.
        # Absence, however, is conclusive: no session cookie means no session.
        cookie_account_id = None
        try:
            cookies = await self._e._browser.cookies()
            has_session = any(c.get('name') in ('__Secure-1PSID', '__Secure-3PSID', 'SID') and '.google.com' in c.get('domain', '') for c in cookies)
            if not has_session:
                return {"logged_in": False, "account_id": None, "status": "not_logged_in"}
            active_profile = getattr(self._e, 'active_profile', None)
            if active_profile:
                try:
                    cache = self._e._load_profile_cache()
                    email = cache.get(active_profile, {}).get('user_name', '').strip()
                    # Cached profile metadata: only a name to attach to a login the
                    # DOM has confirmed, never evidence of one.
                    cookie_account_id = email or None
                except Exception:
                    pass
        except Exception as e:
            logger.warning("get_account_info cookie check failed: %s", e)

        # Brief stability wait, then try network idle
        await self._e._page.wait_for_timeout(200)
        try:
            await self._e._page.wait_for_load_state("networkidle", timeout=3000)
        except Exception:
            pass  # Proceed even if network idle times out

        # Selector 1: Google Account button (logged-in indicator)
        avatar_selectors = 'a[href*="accounts.google.com/SignOut"], [aria-label*="Google Account"], img.mavatar-image, img.gb_n, img[src*="googleusercontent.com/a/"]'
        avatar_locators = self._e._page.locator(avatar_selectors)

        # Selector 2: Sign-in button (not-logged-in indicator)
        signin_selectors = 'a[href*="accounts.google.com/ServiceLogin"], button:has-text("Sign in"), a:has-text("Sign in")'
        signin_locators = self._e._page.locator(signin_selectors)

        # Find the first VISIBLE element for avatar
        is_logged_in = False
        target_avatar = None
        count_avatar = await avatar_locators.count()
        for i in range(count_avatar):
            if await avatar_locators.nth(i).is_visible():
                is_logged_in = True
                target_avatar = avatar_locators.nth(i)
                break

        # Find the first VISIBLE element for sign in
        is_not_logged_in = False
        target_signin = None
        count_signin = await signin_locators.count()
        for i in range(count_signin):
            if await signin_locators.nth(i).is_visible():
                is_not_logged_in = True
                target_signin = signin_locators.nth(i)
                break

        # A visible sign-in control outranks a visible avatar: the signed-out Gemini
        # landing page renders both, and reading the avatar first is what let a dead
        # session pass as live.
        if is_not_logged_in:
            return {"logged_in": False, "account_id": None, "status": "not_logged_in"}

        if is_logged_in and target_avatar:
            account_id = cookie_account_id or "Unknown Account"
            try:
                # Traverse up from the element to find an aria-label or title with the email
                aria_label = await target_avatar.evaluate('''el => {
                    let current = el;
                    for (let i = 0; i < 5; i++) {
                        if (!current) break;
                        let label = current.getAttribute('aria-label') || current.getAttribute('title') || current.getAttribute('data-tooltip');
                        if (label && label.includes('@')) return label;
                        if (label && label.toLowerCase().includes('google account')) return label;
                        current = current.parentElement;
                    }
                    return null;
                }''')
                if aria_label:
                    match_email = re.search(r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,})\b", aria_label)
                    match_name = re.search(r"Google Account:\s*(.*?)\s*\(", aria_label, re.I)
                    if match_email:
                        account_id = match_email.group(1)
                    elif match_name:
                        account_id = match_name.group(1)
                    elif ':' in aria_label:
                        # A bare "Google Account" label (2026-12 Gemini redesign) carries
                        # no identity: keep the cached profile email instead.
                        account_id = aria_label.split(':')[-1].strip()
            except Exception:
                pass

            return {"logged_in": True, "account_id": account_id, "status": "logged_in"}

        # Neither indicator visible (SPA mid-render): the sidebar only renders for a
        # live session, so it is the one remaining positive signal worth trusting.
        chat_list = self._e._page.locator(self._dom.conversations_list()).first
        if await chat_list.is_visible():
            return {"logged_in": True,
                    "account_id": cookie_account_id or "Unknown (sidebar detected)",
                    "status": "logged_in"}

        return {"logged_in": False, "account_id": None, "status": "unknown"}

    async def get_gem_title(self) -> dict:
        """Extracts the Custom Gem Title from the active Gemini page."""
        if not self._e.is_running:
            raise Exception("Browser Engine not started")

        try:
            # We look for the main heading element that typically holds the Gem name
            # in gemini.google.com/gem/*
            title_text = await self._e._page.evaluate('''() => {
                const clean = (t) => t ? t.trim().replace(/\\n/g, ' ') : "";

                // Try to find Name using the reliable legacy selector
                const nameContainer = document.querySelector('.bot-name-container');
                let name = "";
                if (nameContainer) {
                    const temp = nameContainer.cloneNode(true);
                    const badge = temp.querySelector('bot-experiment-badge, .bot-name-container-animation-box');
                    if (badge) badge.remove();
                    name = clean(temp.innerText);
                    if (name) return name;
                }

                // Fallback to document title, stripped of generic "Gemini"
                const docTitle = document.title;
                if (docTitle.includes(" - Gemini") || docTitle === "Gemini") {
                    return docTitle.replace(" - Gemini", "").trim();
                }
                return docTitle;
            }''')

            return {"status": "success", "title": title_text or "Unknown"}
        except Exception as e:
            logger.debug(f"Error extracting gem title: {e}")
            return {"status": "error", "message": str(e)}

    async def get_gem_info(self) -> dict:
        """Extracts the Custom Gem Title AND Description from the active Gemini Gem page."""
        if not self._e.is_running:
            raise Exception("Browser Engine not started")

        try:
            result = await self._e._page.evaluate('''() => {
                const clean = (t) => t ? t.trim().replace(/\\n/g, ' ') : "";

                // --- Extract Name (Exact logic from get_gem_title) ---
                const nameContainer = document.querySelector('.bot-name-container');
                let name = "";
                if (nameContainer) {
                    const temp = nameContainer.cloneNode(true);
                    const badge = temp.querySelector('bot-experiment-badge, .bot-name-container-animation-box');
                    if (badge) badge.remove();
                    name = clean(temp.innerText);
                }
                if (!name) {
                    // Fallback to document title, stripped of generic "Gemini"
                    const docTitle = document.title;
                    if (docTitle.includes(" - Gemini") || docTitle === "Gemini") {
                        name = docTitle.replace(" - Gemini", "").trim();
                    } else {
                        name = docTitle;
                    }
                }

                // --- Extract Description ---
                let description = "";
                // Primary: dedicated description container
                const descContainer = document.querySelector('.bot-description-container');
                if (descContainer) {
                    description = clean(descContainer.innerText);
                }
                // Fallback: look for the subtitle/instruction text near the gem header
                if (!description) {
                    const subtitle = document.querySelector('.bot-subtitle, .bot-instruction-text, .gem-description');
                    if (subtitle) {
                        description = clean(subtitle.innerText);
                    }
                }
                // Fallback: aria-label on the main gem card
                if (!description) {
                    const card = document.querySelector('[data-test-id="gem-card"]');
                    if (card) {
                        const label = card.getAttribute('aria-label') || "";
                        if (label && label !== name) {
                            description = clean(label);
                        }
                    }
                }

                return { name: name || "Unknown Gem", description: description || "" };
            }''')

            return {
                "status": "success",
                "name": result.get("name", "Unknown Gem"),
                "description": result.get("description", "")
            }
        except Exception as e:
            logger.debug(f"Error extracting gem info: {e}")
            return {"status": "error", "message": str(e)}

    # ── DOM helper: read currently attached filenames from Gemini UI ──────────────

    async def _get_attached_filenames(self) -> list[str]:
        """Return list of display filenames currently shown in the attachment strip."""
        # ponytail: new-style image chips are nameless — their "close attachment" label parses to the placeholder name "attachment", so stem-skip only misfires for local files literally named attachment.*
        raw_labels = await self._e._page.evaluate('''() => {
            const buttons = Array.from(document.querySelectorAll('button[data-test-id="cancel-button"], button[aria-label="close attachment" i], button[aria-label^="remove " i]'));
            return buttons.map(btn => btn.getAttribute('aria-label') || '').filter(l => l.length > 0);
        }''')
        filenames = []
        for label in raw_labels:
            parts = label.split()
            low = [p.lower() for p in parts]
            if 'file' in low:
                idx = low.index('file')
                name = ' '.join(parts[idx + 1:]).strip()
            else:
                name = parts[-1].strip()
            if name.endswith('.'):
                name = name[:-1]
            filenames.append(name.strip())
        return filenames

    async def get_current_attachments(self) -> list:
        """Return display filenames of files currently attached in the Gemini input strip."""
        return await self._get_attached_filenames()

    async def attach_file(self, path: str):
        """Upload a single local file to the Gemini prompt input.

        Skips if a file with the same stem is already attached (Gemini renames
        extensions on upload, so stem-matching avoids duplicate uploads).
        """
        if not os.path.exists(path):
            raise FileNotFoundError(f"attach_file: file not found: {path}")

        stem = os.path.splitext(os.path.basename(path))[0].lower()
        attached = await self._get_attached_filenames()
        attached_stems = [os.path.splitext(n)[0].lower() for n in attached]

        if stem in attached_stems:
            logger.debug("attach_file: already attached (stem match): %s", path)
            return

        # Click style per control, verified live (see DOM_SELF_HEALING §7b): the
        # upload menu opens ONLY on trusted Playwright clicks — synthetic JS clicks
        # silently no-op — while the attachment chips are the exact inverse. JS stays
        # as a fallback but must never be treated as proof the menu opened.
        # Trusted clicks carry an explicit short timeout so one swallowed click
        # cannot eat the whole retry budget on Playwright's 30s default.
        async def _click(selectors, js):
            """Trusted click first, JS fallback. True if something was hit."""
            for sel in selectors:
                loc = self._e._page.locator(sel).first
                try:
                    if await loc.count() and await loc.is_visible():
                        await loc.click(timeout=3000)
                        return True
                except Exception:
                    continue
            try:
                return bool(await self._e._page.evaluate(js))
            except Exception:
                return False

        # Stem match first: the exact label has already drifted once
        # ("Upload & tools" -> "Upload and tools", 2026-07-21) and only the loose
        # last candidate caught it.
        # Every aria-label candidate is one rename away from missing, and that
        # label has already drifted twice. button.toolbox-drawer-button is the
        # same control addressed by class instead: discover_capabilities opens
        # this very drawer through it, so it is proven live on every scan.
        menu_selectors = ('button[aria-label*="Upload" i][aria-label*="tools" i]',
                          'button[aria-label="Upload & tools"]',
                          'button[aria-label="Open upload file menu"]',
                          'button.toolbox-drawer-button',
                          'button[aria-label*="upload" i]')
        open_menu_js = '''() => {
            const btn =
                document.querySelector('button[aria-label="Upload & tools"]') ||
                document.querySelector('button[aria-label="Open upload file menu"]') ||
                document.querySelector('button[aria-label*="upload" i]') ||
                (document.querySelector('mat-icon[data-mat-icon-name="add_2"]') || {}).closest?.('button') ||
                (document.querySelector('mat-icon[fonticon="add"]') || {}).closest?.('button');
            if (!btn) return false;
            btn.click();
            return true;
        }'''

        # 2026-12 redesign: the live menu is gem-menu > gem-menu-item ("Upload files");
        # the old mat-action-list buttons still mount but Playwright sees them hidden.
        # Two live front-ends (2026-12): gem-menu-item, and a variant whose items are
        # plain div[role=menuitem] with the icon ligature in their text.
        item_selectors = ('[role="menuitem"]:has-text("Upload files"):visible',
                          'gem-menu-item:has-text("Upload files")',
                          '[data-test-id="local-images-files-uploader-icon"]')
        # Scoped to real menu items: the old fallback scanned every span on the page
        # and happily "clicked" the composer's own label, masking a menu that had
        # never opened.
        pick_local_js = '''() => {
            const explicit = document.querySelector(
                '[data-test-id="local-images-files-uploader-icon"]');
            const item = explicit && explicit.closest('.mat-mdc-menu-item, [role="menuitem"], button');
            if (item) { item.click(); return true; }
            const opt = Array.from(document.querySelectorAll(
                '.mat-mdc-menu-item, [role="menuitem"]'))
                .find(i => /upload|attach/i.test(i.innerText));
            if (opt) { opt.click(); return true; }
            return false;
        }'''

        async def _menu_open():
            """True if the drawer is already showing items."""
            try:
                return await self._e._page.locator(
                    '[role="menuitem"]:visible').first.is_visible(timeout=1000)
            except Exception:
                return False

        async def _menu_contents():
            """Item labels of the open menu — the evidence that says why a click failed."""
            try:
                return await self._e._page.evaluate(
                    '''() => Array.from(document.querySelectorAll(
                           '.mat-mdc-menu-item, [role="menuitem"]'))
                           .map(i => (i.innerText || '').trim()).filter(Boolean)''')
            except Exception:
                return []

        for attempt in range(2):
            try:
                async with self._e._page.expect_file_chooser(timeout=15_000) as fc_info:
                    # That button is a toggle, so clicking it while the drawer is
                    # already open CLOSES it. apply_settings leaves the drawer
                    # open, so the first file of every cycle shut the menu it was
                    # trying to use and then reported the item as missing.
                    if not await _menu_open():
                        if not await _click(menu_selectors, open_menu_js):
                            raise Exception("upload menu button not found")

                    # _click's verdict is not proof the menu opened: its JS
                    # fallback reports success while silently no-opping on this
                    # control, which surfaced as "menu item not found" against an
                    # empty menu — blaming the item for a menu that never opened.
                    # The items are the proof, so wait for them (same selector
                    # discover_capabilities enumerates) and name that failure.
                    try:
                        await self._e._page.locator(
                            '[role="menuitem"]:visible'
                        ).first.wait_for(state="visible", timeout=6000)
                    except Exception:
                        raise Exception("upload menu did not open")

                    # SPA render race: the local-upload item can mount a beat
                    # after its siblings, so give it its own grace period.
                    try:
                        await self._e._page.locator(item_selectors[0]).first.wait_for(
                            state="visible", timeout=3000)
                    except Exception:
                        pass  # fall through — pick_local_js matches by label too

                    if not await _click(item_selectors, pick_local_js):
                        raise Exception("local-upload menu item not found")

                    # The first upload on a profile shows a "Creating content from
                    # images and files" consent dialog; the chooser only opens after
                    # Agree, so dismiss it inside the expect_file_chooser window.
                    await self.dismiss_agreement_popups()

                    chooser = await fc_info.value
                    await chooser.set_files(path)
                break
            except Exception as e:
                # The menu's own items say whether it opened at all, and a
                # "Sign in to try tools" entry means the profile is signed out —
                # the upload item never opens a chooser in that state.
                logger.info("attach_file: menu path %d did not work for %s (falls back to direct input): %s | menu items: %s",
                            attempt + 1, path, str(e).splitlines()[0], await _menu_contents())
                await self._e._page.keyboard.press("Escape")
                if attempt == 0:
                    # Feed the page's own hidden file input. Both live front-ends keep
                    # one (accept image/*); on the variant whose menu opens no chooser
                    # this is the only path. A new chip proves it worked.
                    before = len(await self._get_attached_filenames())
                    try:
                        await self._e._page.locator(
                            'input[type="file"][accept*="image"]').first.set_input_files(path)
                        await self.dismiss_agreement_popups()
                        await self._e.interruptible_sleep(2.5)
                    except Exception as fe:
                        logger.info("attach_file: direct input fallback failed: %s", fe)
                    if len(await self._get_attached_filenames()) > before:
                        logger.info("attach_file: uploaded via direct file input: %s", path)
                        return
                    await self._e.interruptible_sleep(1.0)
                else:
                    raise

        await self.dismiss_agreement_popups()
        await self._e.interruptible_sleep(2.5)
        logger.debug("attach_file: uploaded %s", path)

    async def remove_file(self, path: str):
        """Click the cancel button for the file whose name stem matches `path`.

        Gemini renames extensions on upload, so matching is done by stem.
        """
        stem = os.path.splitext(os.path.basename(path))[0].lower()
        attached = await self._get_attached_filenames()

        for display_name in attached:
            if os.path.splitext(display_name)[0].lower() == stem:
                selector = (
                    f'button[data-test-id="cancel-button"][aria-label*="{display_name}"]'
                )
                btn = self._e._page.locator(selector).first
                if await btn.is_visible():
                    await btn.click()
                    await self._e.interruptible_sleep(0.8)
                    logger.debug("remove_file: removed %s", display_name)
                    return
        logger.debug("remove_file: no attachment matched stem %s", stem)

    async def submit(self):
        """Click the Send / Submit button.

        Tries keyboard Enter first; falls back to button click if the prompt
        remains in the input box after 0.8 s (matches v1 behaviour).
        """
        await self._e._page.keyboard.press('Enter')
        await asyncio.sleep(0.8)

        still_has_text = await self._e._page.evaluate('''() => {
            const ed = document.querySelector(
                ".ql-editor, div[aria-label='Enter a prompt for Gemini'], "
                + "div[aria-label='Enter a prompt here']");
            return !!(ed && ed.innerText && ed.innerText.trim().length > 0);
        }''')
        if still_has_text:
            logger.debug("submit: Enter did not clear input — clicking Send button")
            btn = self._e._page.locator(self._dom.submit_button()).first
            if await btn.is_visible(timeout=2_000):
                await btn.click()

        await self.dismiss_agreement_popups()

    async def wait_for_response(self, timeout: int = 180) -> dict:
        """Poll the Gemini DOM until generation is complete.

        Returns a dict with keys: status, message.
        status values: 'success', 'refused', 'quota_exceeded', 'stopped',
                       'reset', 'error', 'timeout'.
        """
        # Snapshot src of the last image before monitoring (for new-image detection)
        last_seen_src = await self._e._page.evaluate('''() => {
            const resps = Array.from(document.querySelectorAll(
                'section[data-test-id=model-response], model-response, structured-content-container.model-response-text, message-content'));
            const top = resps.filter(el => !resps.some(p => p !== el && p.contains(el)));
            if (!top.length) return null;
            const img = top[top.length - 1].querySelector(
                '[data-testid=image-media-container] img, single-image img, img.generated-image, .generated-image img, '
                + '.image-container img, img[alt*="generated" i], img[src^="blob:"]');
            return img ? img.src : null;
        }''')

        quota_kws = ['quota exceeded', 'daily limit', 'reached your limit']
        refused_kws: list[str] = []

        has_started = False
        start_gen_time: float | None = None
        idle_start: float | None = None
        last_gen_time: float | None = None
        last_logged = ''
        reset_since = None

        iterations = max(1, timeout // 2)
        for _ in range(iterations):
            if self._e._stop_automation_event.is_set():
                try:
                    await self.stop_response()
                except Exception:
                    pass
                return {'status': 'stopped', 'message': 'Monitoring interrupted by stop signal.'}
            data = await self._e._page.evaluate('''(args) => {
                const bodyText = document.body.innerText.toLowerCase();
                for (const kw of args.quota) {
                    if (bodyText.includes(kw)) return { status: "quota_exceeded", text: kw };
                }
                const isVisible = el => {
                    if (!el) return false;
                    const s = window.getComputedStyle(el);
                    return s.display !== "none" && s.visibility !== "hidden" && s.opacity !== "0";
                };
                const stopIcon =
                    document.querySelector('button[aria-label="Stop response"]') ||
                    document.querySelector('mat-icon[data-mat-icon-name="stop"]') ||
                    document.querySelector('mat-icon[fonticon="stop"]') ||
                    document.querySelector('mat-icon[data-mat-icon-name="stop_circle"]') ||
                    document.querySelector('mat-icon[fonticon="stop_circle"]') ||
                    (() => {
                        const sb = document.querySelector(
                            "gem-icon-button.submit mat-icon, gem-icon-button.send-button mat-icon");
                        if (!sb) return null;
                        const n = sb.getAttribute("data-mat-icon-name") || sb.getAttribute("fonticon") || "";
                        return (n && n !== "arrow_upward" && n !== "send" && n !== "send_spark") ? sb : null;
                    })();
                const progressBar = document.querySelector("mat-progress-bar");
                const activeContainer = document.querySelector("section.processing-state_container--processing");
                const imgShimmer = document.querySelector(".image-gen-shimmer-placeholder");
                const imgOverlay = document.querySelector("[data-test-id=\\\"image-loading-overlay\\\"]");
                const procHeader = Array.from(document.querySelectorAll(".response-container-header-processing-state"))
                    .some(e => isVisible(e) && e.getBoundingClientRect().width > 0);

                if (stopIcon || isVisible(progressBar) || isVisible(activeContainer) || imgShimmer || isVisible(imgOverlay) || procHeader) {
                    const refusalKws = args.refused || [];
                    let genText = "";
                    if (activeContainer) {
                        const pv = document.querySelector("structured-content-container.processing-state-visible");
                        if (pv) {
                            const pvTxt = (pv.querySelector(".model-response-text") || pv).innerText.trim();
                            if (pvTxt && refusalKws.some(kw => pvTxt.toLowerCase().includes(kw.toLowerCase())))
                                return { status: "refused", text: pvTxt };
                        }
                        const lbl = activeContainer.querySelector(".processing-state_ext-name_label span");
                        const ph  = activeContainer.querySelector(".processing-state_ext-name_placeholder span");
                        if (lbl && lbl.textContent) { genText = lbl.textContent.trim(); }
                        else if (ph && ph.textContent) { genText = ph.textContent.trim(); }
                        else {
                            const cl = activeContainer.cloneNode(true);
                            cl.querySelectorAll(".cdk-visually-hidden,[aria-hidden=\\"true\\"]").forEach(e => e.remove());
                            genText = cl.textContent.trim();
                        }
                    } else {
                        const allR = Array.from(document.querySelectorAll(
                            "section[data-test-id=model-response], model-response, structured-content-container.model-response-text, message-content"));
                        const top = allR.filter(el => !allR.some(p => p !== el && p.contains(el)));
                        const last = top.length ? top[top.length - 1] : null;
                        if (last) {
                            const cn = last.querySelector(".model-response-text") || last.querySelector(".message-content") || last;
                            const cl = cn.cloneNode(true);
                            cl.querySelectorAll(".cdk-visually-hidden,[aria-hidden=\\"true\\"]").forEach(e => e.remove());
                            genText = cl.textContent.trim();
                            if (genText && refusalKws.some(kw => genText.toLowerCase().includes(kw.toLowerCase())))
                                return { status: "refused", text: genText };
                        }
                    }
                    return { status: "generating", text: genText };
                }

                const sendModes = [
                    "mat-icon[data-mat-icon-name=\\"arrow_upward\\"]",
                    "mat-icon[fonticon=\\"arrow_upward\\"]",
                    "mat-icon[data-mat-icon-name=\\"send\\"]",
                    "mat-icon[fonticon=\\"send\\"]",
                    "mat-icon[data-mat-icon-name=\\"send_spark\\"]",
                    "mat-icon[fonticon=\\"send_spark\\"]",
                ];
                const inSendMode = sendModes.some(s => !!document.querySelector(s));
                const isGenerating = !!(stopIcon || isVisible(progressBar) || isVisible(activeContainer) || imgShimmer || isVisible(imgOverlay) || procHeader);
                const sendReady = (inSendMode && !!(
                    document.querySelector("[data-test-id=\\"send-button-container\\"].visible") ||
                    document.querySelector("gem-icon-button.send-button[aria-disabled=\\"false\\"]") ||
                    document.querySelector("gem-icon-button.submit[aria-disabled=\\"false\\"]") ||
                    document.querySelector("button[aria-label=\\"Send message\\"]:not([disabled])")
                )) || (!isGenerating && !sendModes.some(s => !!document.querySelector(s)));

                if (!sendReady) return { status: "loading", text: "" };

                const allR = Array.from(document.querySelectorAll(
                    "section[data-test-id=model-response], model-response, structured-content-container.model-response-text, message-content"));
                const top = allR.filter(el => !allR.some(p => p !== el && p.contains(el)));
                if (!top.length) return { status: "reset", text: "",
                    inputEmpty: !(document.querySelector(".ql-editor") || {innerText:""}).innerText.trim(),
                    attachmentCount: document.querySelectorAll("button[data-test-id=\\"cancel-button\\"], button[aria-label=\\"close attachment\\" i], button[aria-label^=\\"remove \\" i]").length };

                const last = top[top.length - 1];
                const imgEl = last.querySelector(
                    "[data-testid=image-media-container] img, single-image img, img.generated-image, .generated-image img, "
                    + ".image-container img, img[alt*=\\"generated\\" i], img[src^=\\"blob:\\"]");
                const hasImg = !!imgEl && imgEl.src && imgEl.src !== "about:blank" &&
                    (!args.last_seen_src || imgEl.src !== args.last_seen_src);
                if (hasImg) return { status: "success", text: "" };

                const cn = last.querySelector(".model-response-text") || last.querySelector(".message-content") || last;
                const respText = cn.innerText.trim();
                const refusalKws = args.refused || [];
                if (refusalKws.some(kw => respText.toLowerCase().includes(kw.toLowerCase())) && respText)
                    return { status: "refused", text: respText };

                return { status: "idle_no_img", text: respText };
            }''', {'quota': quota_kws, 'refused': refused_kws, 'last_seen_src': last_seen_src})

            status = data['status']
            text = data.get('text', '') or ''
            now = time.time()

            if text and text != last_logged and len(text) > 2:
                flat = ' '.join(text.replace('\n', ' ').split())
                logger.debug('Gemini: "%s"', flat[:200])
                last_logged = text

            if status == 'generating':
                idle_start = None
                last_gen_time = now
                if not has_started:
                    has_started = True
                    start_gen_time = now
            elif status == 'success':
                return {'status': 'done', 'has_image': True, 'text': text}
            elif status == 'quota_exceeded':
                return {'status': 'error', 'message': 'Quota exceeded. Please wait before retrying.'}
            elif status == 'refused':
                return {'status': 'done', 'has_image': False, 'text': text, 'refused': True}
            elif status == 'idle_no_img':
                if text:
                    logger.debug('Idle with text — completed text response.')
                    return {'status': 'done', 'has_image': False, 'text': text}
                if not idle_start:
                    idle_start = now
                if has_started and last_gen_time and (now - last_gen_time > 10.0):
                    return {'status': 'error', 'message': 'Stopped or failed to generate image.'}
                if not has_started and (now - idle_start) > 20.0:
                    return {'status': 'error', 'message': 'Sustained idle with no image and no text.'}
            elif status == 'reset':
                if has_started:
                    return {'status': 'error', 'message': 'Gemini page reset unexpectedly during generation.'}
                # The redesigned UI shows its own loader (luma-veil-loader) for a few
                # seconds before any model-response mounts, which looked exactly like a
                # reset. Only a no-response state that persists is a real reset.
                reset_since = reset_since or now
                if now - reset_since > 20.0:
                    return {'status': 'reset', 'message': 'Gemini reset before generation started.'}
            if status != 'reset':
                reset_since = None

            await asyncio.sleep(2)

        return {'status': 'timeout', 'message': f'Timed out after {timeout}s waiting for response.'}
