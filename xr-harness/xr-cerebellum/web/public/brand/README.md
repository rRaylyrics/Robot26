# XR brand asset

`xr-mark.png` is the unmodified color mark clipped from section 1.2.3 (page 10) of the official 自变量品牌视觉系统手册 1.0 supplied by the project owner. Preserve its proportions and colors. The source PDF is not redistributed here.

`src/workflow.css` uses section 2.4 (page 32): blue `#4AABFF`, purple `#6E5FE8`, pink `#F154B1`, coral `#FF5B5B`, black and white. Operational success, warning and stop states keep separate semantic colors.

`xr-mark.svg` contains the original vector outline and linear sRGB gradient extracted from the same section of the manual. It has a transparent background, no embedded bitmap and no external dependencies. Preserve the path geometry and gradient stops.

`../xr/favicon.svg` uses that vector artwork centered in a transparent square viewBox for browser tabs and the app manifest. It is declared for `any` use, not as a maskable asset. The icon URL is versioned so existing tabs can refresh an older cached mark.
