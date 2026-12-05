# @x2robot/xr-brand

English | [中文](README.zh.md)

Recovered XR branding and appearance controls.

Open **Plugins → XR-Agent bundle → XR settings** to edit the brand. The **Conversation home** section controls the headline, badge, and artwork. A blank home headline inherits the sidebar slogan. A blank badge label uses the active language's Preview label whenever the badge is enabled.

The home background defaults to a small field of gradient tiles that slowly fade and drift. Choose **Static** or **Off**, adjust its opacity, or enter a custom HTTPS or same-origin image URL. A missing or unavailable custom image uses the bundled backdrop. Built-in line illustrations have transparent backgrounds and use the active palette’s accent. Reduced-motion preferences turn off all movement.

The standalone DSH appearance setting offers light, dark, and system modes. XR settings also offer blue and pink, blue, and monochrome brand colors. Inside Cerebellum, the managed Brain frame reads the platform's active palette for the sidebar, chat, controls, and home illustrations. The standalone preference applies when Brain opens on its own.

See the [suite guide](../../README.md) for installation, configuration, model/token effects, verification and deployment limitations.

The running indicator chooses a playful XR phrase per Turn and uses the logo gradient for its text and robot icon. Chat still owns elapsed time, disconnected pauses and hidden holding states. In the platform embed, Cerebellum owns a draggable, resizable task window with minimize and maximize controls. It does not occupy the conversation footer or send task-control messages through the frame.

In the platform embed, the session sidebar contains a compact, initially expanded Getting Started checklist owned by Cerebellum. The checklist reads device, model, and task state; scene and execution checks require operator confirmation. Its actions open existing setup and record views without dispatching a task.
