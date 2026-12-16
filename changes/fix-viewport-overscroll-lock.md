### Fixed

- **Desktop and web viewport scroll lock**: Lock `html`, `body`, and `#root` to the viewport with `overflow: hidden` and `overscroll-behavior: none`, establish `position: relative` containment across the shell, sidebar, and route scroll panes so screen-reader-only (`position: absolute`) nodes cannot stretch root document height, and re-layout Electron `WebContentsView` bounds across maximize and full-screen transitions.
