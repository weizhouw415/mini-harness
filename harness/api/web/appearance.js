(() => {
  const root = document.documentElement;
  const theme = document.getElementById("theme-toggle");
  const snow = document.getElementById("snow-toggle");
  const canvas = document.getElementById("snow");
  const ctx = canvas.getContext("2d");
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  let flakes = [];
  let bank;
  let frame = 0;
  let last = 0;
  let width = 0;
  let height = 0;

  function preference(key, value) {
    try {
      if (value === undefined) return localStorage.getItem(key);
      localStorage.setItem(key, value);
    } catch {
      // Preferences still work for this page when storage is blocked.
    }
  }

  function paint(time) {
    const dark = root.dataset.theme === "dark";
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = dark ? "#d7e9ff" : "#a79ce8";
    for (const flake of flakes) {
      const y = (flake.y + time * flake.speed) % height;
      const x = flake.x + Math.sin(time * 0.85 + flake.x) * 7;
      ctx.globalAlpha = flake.opacity * Math.min(1, y / 22);
      ctx.beginPath();
      ctx.arc(x, y, flake.radius, 0, 2 * Math.PI);
      ctx.fill();
    }

    ctx.globalAlpha = 0.94;
    ctx.fill(bank);
  }

  function snowbank() {
    // Build the uneven edge once per resize, tapering at the rounded corners.
    const path = new Path2D();
    path.moveTo(14, height);
    let depth = 3;
    for (let x = 14; x <= width - 14; x++) {
      const taper = Math.min(1, (x - 14) / 17, (width - 14 - x) / 17);
      depth += (3.3 - depth) * .09 + (Math.random() - .5) * 1.1;
      path.lineTo(x, height - taper * Math.max(1, depth));
    }
    path.lineTo(width - 14, height);
    return path;
  }

  function animate(now) {
    if (now - last >= 32) {
      paint(now / 1000);
      last = now;
    }
    frame = requestAnimationFrame(animate);
  }

  function refresh() {
    cancelAnimationFrame(frame);
    const enabled = snow.getAttribute("aria-pressed") === "true";
    canvas.hidden = !enabled;
    snow.title = enabled ? "关闭飘雪" : "开启飘雪";
    if (!enabled || document.hidden || !canvas.clientWidth) return;
    width = canvas.clientWidth;
    height = canvas.clientHeight;
    const scale = Math.min(devicePixelRatio, 2);
    canvas.width = width * scale;
    canvas.height = height * scale;
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    bank = snowbank();
    flakes = Array.from({length: Math.ceil(width * height / 1450)}, () => ({
      x: Math.random() * (width - 28) + 14,
      y: Math.random() * height,
      speed: 9 + Math.random() * 17,
      radius: .5 + Math.random() * 1.05,
      opacity: .28 + Math.random() * .59,
    }));
    paint(0);
    if (!reduced.matches) frame = requestAnimationFrame(animate);
  }

  function setTheme(value) {
    root.dataset.theme = value;
    theme.title = value === "dark" ? "切换到浅色" : "切换到深色";
    theme.setAttribute("aria-label", theme.title);
    refresh();
  }

  theme.addEventListener("click", () => {
    setTheme(root.dataset.theme === "dark" ? "light" : "dark");
    preference("mini-harness.theme", root.dataset.theme);
  });
  snow.addEventListener("click", () => {
    const enabled = snow.getAttribute("aria-pressed") !== "true";
    snow.setAttribute("aria-pressed", String(enabled));
    preference("mini-harness.snow", String(enabled));
    refresh();
  });
  snow.setAttribute("aria-pressed", String(preference("mini-harness.snow") !== "false"));
  setTheme(preference("mini-harness.theme") === "light" ? "light" : "dark");
  new ResizeObserver(refresh).observe(canvas);
  reduced.addEventListener("change", refresh);
  document.addEventListener("visibilitychange", refresh);
})();
