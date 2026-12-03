const renderer = globalThis.mermaid;
const diagram = document.getElementById('diagram');

// The frame has an opaque origin. Keep all Mermaid SVG and styles inside it.
renderer?.initialize({
  startOnLoad: false,
  securityLevel: 'strict',
  theme: 'dark',
  htmlLabels: false,
  maxTextSize: 16000,
  maxEdges: 250,
  suppressErrorRendering: true,
  secure: ['secure', 'securityLevel', 'startOnLoad', 'maxTextSize', 'maxEdges',
           'suppressErrorRendering', 'htmlLabels', 'dompurifyConfig', 'themeCSS'],
});

async function render(event) {
  if (event.source !== parent || event.data?.type !== 'artorias-render-diagram') return;
  window.removeEventListener('message', render);
  try {
    const source = event.data.source;
    if (!renderer || typeof source !== 'string' || !source.trim() || source.length > 16000) {
      throw new Error('Invalid diagram source');
    }
    const { svg } = await renderer.render('mermaid-reply', source, diagram);
    diagram.innerHTML = svg;
    const graphic = diagram.firstElementChild;
    if (graphic?.viewBox.baseVal.width > 0 && graphic.viewBox.baseVal.height > 0) {
      graphic.setAttribute('width', graphic.viewBox.baseVal.width);
      graphic.setAttribute('height', graphic.viewBox.baseVal.height);
    }
    parent.postMessage({ type: 'artorias-diagram-result', height: document.body.offsetHeight + 4 }, '*');
  } catch {
    parent.postMessage({ type: 'artorias-diagram-result', height: 0 }, '*');
  }
}
window.addEventListener('message', render);
