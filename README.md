# Aery QGIS v2

Clean rebuild of the **Aery GeoAI Assistant** for **QGIS 4.x**, modeled directly after Aerynel's floating capsule HUD (`GeoAIAssistantCapsule` + `AssistantPanel`).

## Key Design
- **Floating collapsed capsule by default** (`300 × 38 px`, pinned top-right of `iface.mapCanvas()` — never tiled on Hyprland/Wayland, never shrinks the map).
- **Auto-expands on submit** into a translucent glass HUD card (`360 × up to 540 px`) with 5 one-click starter cards, markdown streaming bubbles, collapsible tool pills, on-demand `capture_canvas` previews, inline permission cards, and image attachments.
- **Single source of truth for AI provider/model:** `aery_plugin/core/ai/agent/settings.json` + `~/.local/share/aery_qgis/vault/`.
- **Full Gemini 3 `thoughtSignature` round-trip** on Google Cloud Code Assist (`AntigravityClient`).
- **Diff-gated live viewport + compact layer context** injected only on outbound API messages (static system prompt, clean chat bubbles).
- **Pre-dispatch JSON Schema validation**, `[code]` normalized errors, and capped UI outputs.

## Run Tests
```bash
QT_QPA_PLATFORM=offscreen python3 -m pytest tests -q --tb=short
```
