// Schematic coordinates are illustrative. Only the grouping represents the XML bridges.
const $ = selector => document.querySelector(selector);
const sku = $('#sku');
const command = $('#command');
const binary = command.textContent;
const binaryHint = $('#hint').textContent;
const copyLabel = $('#copy-btn span');
const formats = document.querySelectorAll('.formats button');
const profiles = document.querySelectorAll('[data-profile]');
let reset;

function drawBoard(shared) {
  let wiring = '';
  let devices = '';
  for (const x of [10, 396]) {
    for (const y of [10, 290]) {
      wiring += `<circle cx="${x}" cy="${y}" r="4" fill="white" stroke="#7294cc" stroke-width="2"/>`;
    }
  }
  for (const offset of [-1, 1]) {
    const y = 150 + offset * 55;
    const nic = 150 + offset * 128;
    const bridge = 150 + offset * 102;
    for (let i = 0; i < 4; i++) {
      const x = 59 + 96 * i;
      const bx = shared ? x + (i % 2 ? -48 : 48) : x;
      for (let j = -2; j <= 2; j++) {
        const lane = x + j * 3;
        wiring += `<path d="M${lane} ${y} L${bx + j * 3} ${bridge} L${lane} ${nic}" stroke="#1165ef" stroke-width="1.6"/>`;
        wiring += `<path d="M${lane} ${y} V${150 + offset * (5 + Math.abs(j) * 2)} H${203 + j * 3} V150" stroke="#82afff"/>`;
      }
      if (!shared || i % 2 === 0) {
        wiring += `<rect x="${bx - 13}" y="${bridge - 5}" width="26" height="10" rx="2" fill="#173768" stroke="white"/>
          <path d="M${bx - 10} ${bridge}h20" stroke="#90bcff" stroke-width="4" stroke-dasharray="2 2"/>`;
      }
      for (const side of [-1, 1]) {
        wiring += `<path d="M${x + side * 42} ${y - 26}v52" stroke="#567dbe" stroke-width="4" stroke-dasharray="5 4"/>
          <path d="M${x + side * 27} ${nic - 6}v10" stroke="#79a7e8" stroke-width="5" stroke-dasharray="2 2"/>`;
      }
      devices += `<use href="#adapter" x="${x}" y="${nic}"/><use href="#die" x="${x}" y="${y}"/>`;
    }
  }
  $('#wiring').innerHTML = `<g fill="none">${wiring}</g>`;
  $('#devices').innerHTML = devices;
  const x = shared ? 107 : 155;
  const cx = 294 + .866 * (x - 252);
  const cy = 36 + .5 * (x + 252);
  $('#bridge-label').innerHTML = `<path d="M${cx} ${cy} 81 371H20"/><circle cx="${cx}" cy="${cy}" r="4"/>`;
}

function updateCommand() {
  const format = $('.formats [aria-pressed=true]').textContent;
  const size = sku.value;
  const v = $('.release span').textContent.slice(1);
  const chart = 'oci://ghcr.io/martinforreal/charts/azure-gpu-topology';
  const image = 'ghcr.io/martinforreal/azure-gpu-communication-optimizer';
  const samples = {
    Binary: [binary.replace('Standard_ND96isr_H100_v5', size), binaryHint],
    Docker: [['docker run --rm --read-only --network none', '--cap-drop ALL',
      `${image}:${v}`, `--profile --sku ${size}`].join(' \\\n  '),
      'Requires GHCR read access. Runs the profile check on Linux amd64.'],
    Helm: [['helm template agco', chart, `--version ${v} --namespace agco-system`,
      `--set-string sku=${size}`].join(' \\\n  '),
      'Requires GHCR read access. Renders the DaemonSet without installing it.']
  };
  [command.textContent, $('#hint').textContent] = samples[format];
  $('#source').hidden = format === 'Binary';
  copyLabel.textContent = 'Copy';
}

function updateProfile() {
  const shared = sku.value.endsWith('_v4');
  for (const button of profiles) {
    button.setAttribute('aria-pressed', (button.dataset.profile === 'ndv4') === shared);
  }
  $('#pairing').textContent = shared ? '4 shared PCIe bridges' : '8 dedicated GPU–NIC pairs';
  $('#board-title').textContent = shared
    ? 'NDv4 schematic: two GPUs and two adapters share each of four PCIe bridges.'
    : 'NDv5 schematic: eight GPU and adapter pairs, each on its own PCIe bridge.';
  drawBoard(shared);
  updateCommand();
}

for (const button of profiles) {
  button.onclick = () => {
    if (button.getAttribute('aria-pressed') === 'true') return;
    sku.value = button.dataset.profile === 'ndv4' ? 'Standard_ND96asr_v4' : 'Standard_ND96isr_H100_v5';
    updateProfile();
  };
}
sku.onchange = updateProfile;
for (const button of formats) {
  button.onclick = () => {
    for (const other of formats) other.setAttribute('aria-pressed', other === button);
    updateCommand();
  };
}
$('#copy-btn').onclick = async () => {
  clearTimeout(reset);
  try {
    await navigator.clipboard.writeText(command.textContent);
    copyLabel.textContent = 'Copied';
  } catch {
    const range = document.createRange();
    range.selectNodeContents(command);
    window.getSelection().removeAllRanges();
    window.getSelection().addRange(range);
    copyLabel.textContent = 'Selected';
  }
  reset = setTimeout(() => { copyLabel.textContent = 'Copy'; }, 2000);
};
updateProfile();
