import { accessToken, api, clearAuth, finishLogin, loadConfig, loginUrl, logoutUrl,
  takeCallback, uploadImage, fetchFixedJpeg } from './client.js';

const $ = id => document.getElementById(id);
const LAST_SESSION = 'spqc:last-session';
const MAX_PHOTOS = 9;
const statuses = { PASS: 'Đạt', WARN: 'Cảnh báo', FAIL: 'Có lỗi', ERROR: 'Không xử lý được',
  PENDING: 'Đang chờ', INFO: 'Thông tin' };
let config;
let selected = [];
let cover = null;          // ảnh bìa đang chọn (giữ theo ảnh, không theo vị trí)
let previews = new Map();
const remotePreviews = new Map();
let historyCover;
let current;
let request;
let repairRequest;
let repairPreviewUrl;
let repairTrigger;
let photoRequest;
let photoEdit;
let uploading = false;

function element(tag, content, className) {
  const node = document.createElement(tag);
  if (content) node.textContent = content;
  if (className) node.className = className;
  return node;
}

// Một dòng "Nhãn: nội dung"; nội dung là văn bản thuần, không qua innerHTML.
function labeled(label, text, className) {
  const line = element('p', '', className);
  line.append(element('b', `${label}: `), String(text ?? ''));
  return line;
}

function message(text = '') {
  $('error').textContent = text;
  $('error').hidden = !text;
}

function screen(name) {
  if (name !== 'results') {
    for (const id of ['repair-dialog', 'view-photo-dialog', 'photo-edit-dialog', 'switch-dialog']) {
      if ($(id).open) $(id).close();
    }
  }
  for (const id of ['boot', 'login', 'selection', 'results']) $(id).hidden = id !== name;
  $('sign-out').hidden = name === 'login' || name === 'boot';
}

function cancelRequest() {
  request?.abort();
  request = new AbortController();
  return request.signal;
}

function releasePhotos() {
  for (const url of previews.values()) URL.revokeObjectURL(url);
  for (const { url } of selected) URL.revokeObjectURL(url);
  previews.clear();
  remotePreviews.clear();
  if (historyCover) URL.revokeObjectURL(historyCover);
  historyCover = undefined;
  selected = [];
  cover = null;
  $('photos').value = '';
  renderSelection();
}

function renderSelection() {
  $('thumbnails').replaceChildren(...selected.map((photo, index) => {
    const label = element('label', '', 'thumb');
    const image = element('img');
    image.alt = '';
    image.src = photo.url;
    const frame = element('span', '', 'thumb-frame');   // khung giữ ảnh khi phóng 1,02 lúc rê chuột
    frame.append(image);
    const radio = element('input');
    radio.type = 'radio';
    radio.name = 'cover';
    radio.value = index;
    radio.checked = photo === cover;
    radio.addEventListener('change', () => { cover = photo; });
    const remove = element('button', '×', 'remove-photo');
    remove.type = 'button';
    remove.title = 'Bỏ ảnh này';
    remove.setAttribute('aria-label', `Bỏ ảnh ${photo.file.name}`);
    remove.addEventListener('click', event => { event.preventDefault(); removePhoto(photo); });
    const name = element('span');
    name.append(radio, element('b', photo.file.name));
    label.append(frame, name, remove);
    return label;
  }));
  $('photo-count').textContent = selected.length ? `Đã chọn ${selected.length}/${MAX_PHOTOS} ảnh` : '';
  $('cover-field').hidden = selected.length === 0;
  $('submit').disabled = selected.length === 0;
}

function removePhoto(photo) {
  if ($('photos').disabled) return;
  URL.revokeObjectURL(photo.url);
  selected = selected.filter(item => item !== photo);
  if (cover === photo) cover = selected[0] || null;   // bỏ đúng ảnh bìa: ảnh đầu tiên thành ảnh bìa
  renderSelection();
  message();
}

function showLogin(error) {
  cancelRequest();
  current = undefined;
  releasePhotos();
  clearAuth();
  screen('login');
  message(error);
}

function showSelection() {
  cancelRequest();
  current = undefined;
  sessionStorage.removeItem(LAST_SESSION);
  releasePhotos();
  renderHistory();
  screen('selection');
  message();
}

// ---------- Lô đã kiểm: lưu trên trình duyệt, mỗi tài khoản một danh sách ----------
// Kết quả trên máy chủ tự xóa sau 7 ngày, nên lịch sử cũng chỉ giữ 7 ngày.
const HISTORY_MAX = 12;
const HISTORY_MS = 7 * 24 * 60 * 60 * 1000;
const historyUrls = new Map();

function historyKey() {
  try {
    const payload = accessToken()?.split('.')[1];
    const sub = payload && JSON.parse(atob(payload.replace(/-/g, '+').replace(/_/g, '/'))).sub;
    return typeof sub === 'string' && /^[\w-]{1,128}$/.test(sub) ? `spqc:history:${sub}` : null;
  } catch { return null; }
}

function readHistory() {
  const key = historyKey();
  if (!key) return [];
  try {
    const list = JSON.parse(localStorage.getItem(key));
    const cutoff = Date.now() - HISTORY_MS;
    return Array.isArray(list) ? list.filter(item =>
      /^[a-f0-9]{32}$/.test(item?.id) && Number.isFinite(item.at) && item.at > cutoff) : [];
  } catch { return []; }
}

function writeHistory(list) {
  const key = historyKey();
  if (!key) return;
  try { localStorage.setItem(key, JSON.stringify(list.slice(0, HISTORY_MAX))); }
  catch { /* hết chỗ lưu thì chỉ mất lịch sử, không ảnh hưởng kiểm ảnh */ }
}

function updateHistory(id, change) {
  const list = readHistory();
  const item = list.find(entry => entry.id === id);
  if (item) { Object.assign(item, change); writeHistory(list); }
}

// Ảnh bìa thu nhỏ 96 px, lưu dạng data URL. CSP không cho <img> đọc data:, nên khi hiện
// thì đổi lại thành blob:.
async function thumbnail(file) {
  try {
    const bitmap = await createImageBitmap(file);
    const scale = 96 / Math.max(bitmap.width, bitmap.height);
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    canvas.getContext('2d').drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close?.();
    return canvas.toDataURL('image/jpeg', 0.7);
  } catch { return ''; }
}

function thumbnailUrl(dataUrl) {
  const match = /^data:image\/jpeg;base64,([A-Za-z0-9+/=]+)$/.exec(dataUrl || '');
  if (!match) return '';
  try {
    const bytes = Uint8Array.from(atob(match[1]), char => char.charCodeAt(0));
    return URL.createObjectURL(new Blob([bytes], { type: 'image/jpeg' }));
  } catch { return ''; }
}

function clearHistoryImages(target) {
  for (const url of historyUrls.get(target) || []) URL.revokeObjectURL(url);
  historyUrls.delete(target);
}

function renderHistory(target = 'history-list') {
  clearHistoryImages(target);
  const urls = [];
  historyUrls.set(target, urls);
  const switching = target === 'switch-list';
  const list = readHistory().filter(item => !switching || item.id !== current?.id);
  $(switching ? 'switch-empty' : 'history').hidden = switching ? list.length > 0 : list.length === 0;
  $(target).replaceChildren(...list.map(item => {
    const button = element('button', '', 'history-item');
    button.type = 'button';
    const frame = element('span', '', 'history-thumb');
    const url = thumbnailUrl(item.thumb);
    if (url) {
      urls.push(url);
      const image = element('img');
      image.alt = '';
      image.src = url;
      frame.append(image);
    }
    const at = new Date(item.at);
    const two = value => String(value).padStart(2, '0');
    const when = `${two(at.getDate())}/${two(at.getMonth() + 1)} ${two(at.getHours())}:${two(at.getMinutes())}`;
    const chips = element('span', '', 'history-chips');
    if (item.summary) {
      for (const key of ['PASS', 'WARN', 'FAIL', 'ERROR']) {
        if (item.summary[key] > 0) chips.append(element('span', `${statuses[key]}: ${item.summary[key]}`,
          `chip ${key.toLowerCase()}`));
      }
    } else chips.append(element('span', 'Chưa có kết quả', 'chip pending'));
    const text = element('span', '', 'history-text');
    text.append(element('b', String(item.name || 'Lô ảnh')),
      element('small', `${when} · ${Number(item.count) || 0} ảnh`), chips);
    button.append(frame, text);
    button.addEventListener('click', () => {
      if (uploading) return;
      if (switching) $('switch-dialog').close();
      openSession(item.id);
    });
    const row = element('li');
    row.append(button);
    return row;
  }));
}

function openSession(id) {
  const signal = cancelRequest();
  releasePhotos();
  current = { id };
  sessionStorage.setItem(LAST_SESSION, id);
  displayResults();
  $('results-title').focus();
  void poll(signal);
}

// Mỗi lần chọn (hoặc thả) ảnh thì cộng thêm vào lựa chọn hiện có, tối đa MAX_PHOTOS ảnh.
function choose(files) {
  $('photos').value = '';   // để chọn lại được đúng file vừa bỏ
  if (!files.length || $('photos').disabled) return;
  const added = [];
  for (const file of files) {
    const type = file.type || (/\.png$/i.test(file.name) ? 'image/png' :
      /\.jpe?g$/i.test(file.name) ? 'image/jpeg' : '');
    const validName = file.name.trim() && !/[\x00-\x1f]/.test(file.name) &&
      new TextEncoder().encode(file.name).length <= 255;
    if (!validName || !['image/jpeg', 'image/png'].includes(type) ||
        file.size < 1 || file.size > 5 * 1024 * 1024) {
      message(`Ảnh “${file.name}” cần là JPEG hoặc PNG, có tên hợp lệ và dung lượng từ 1 byte đến 5 MB.`);
      return;
    }
    const duplicate = [...selected, ...added].some(({ file: other }) =>
      other.name === file.name && other.size === file.size && other.lastModified === file.lastModified);
    if (!duplicate) added.push({ file, type });
  }
  if (selected.length + added.length > MAX_PHOTOS) {
    const room = MAX_PHOTOS - selected.length;
    message(`Mỗi lô tối đa ${MAX_PHOTOS} ảnh. Đã chọn ${selected.length} ảnh, ` +
      (room ? `chỉ thêm được ${room} ảnh nữa.` : 'hãy bỏ bớt ảnh trước khi thêm.'));
    return;
  }
  for (const item of added) selected.push({ ...item, url: URL.createObjectURL(item.file) });
  if (!cover) cover = selected[0] || null;
  renderSelection();
  message(added.length < files.length ? 'Đã bỏ qua ảnh trùng với ảnh đã chọn.' : '');
}

function findingList(findings) {
  const list = element('ul', '', 'findings');
  for (const finding of findings) {
    const item = element('li', '', `finding ${String(finding.level || '').toLowerCase()}`);
    item.append(element('strong', `${finding.rule} · ${statuses[finding.level] || finding.level}`),
      labeled({ INFO: 'Lưu ý', WARN: 'Cảnh báo' }[finding.level] || 'Lỗi', finding.message, 'problem'));
    // Kết quả cũ (trước khi có advice) chỉ có message.
    if (finding.advice) item.append(labeled('Lời khuyên', finding.advice, 'advice'));
    if (finding.images?.length) item.append(element('p', 'Ảnh: ' + finding.images.map(id =>
      current?.names?.get(id) || id).join(' · '), 'hint'));
    if (finding.source) item.append(element('p', `Nguồn: ${finding.source}`, 'hint'));
    list.append(item);
  }
  return list;
}

function hasRepair(image) {
  return ['FIXED', 'PARTIAL'].includes(image.fix?.state);
}

function repairStatus(fix) {
  if (!Array.isArray(fix.findings)) return element('span', 'Chưa có kết quả kiểm lại', 'chip warn');
  const hasError = fix.findings.some(finding => finding.level === 'FAIL');
  const passed = fix.state === 'FIXED' && fix.findings.every(finding => finding.level === 'INFO');
  if (passed && fix.method === 'CROP') {
    return fix.cropFrame
      ? element('span', 'Đạt các mục đã đo', 'chip pass')
      : element('span', 'Cần kiểm tra khung cắt', 'chip warn');
  }
  return element('span', passed ? 'Bản sửa đạt' : 'Bản sửa chưa đạt',
    `chip ${passed ? 'pass' : hasError ? 'fail' : 'warn'}`);
}

function renderRepairDetails(image) {
  const fix = image.fix;
  const findings = Array.isArray(fix.findings) ? fix.findings : [];
  const method = { CROP: 'Đã cắt khung ảnh', PAD: 'Đã đệm viền', CLEAN: 'Đã xóa dữ liệu vị trí GPS' };
  const detail = $('repair-details');
  const heading = element('div', '', 'repair-detail-heading');
  heading.append(element('h3', 'Kết quả kiểm bản sửa'), repairStatus(fix));
  const { width, height } = fix.metrics || {};
  const operation = method[fix.method] || 'Đã tạo bản sửa';
  const resized = Number.isFinite(width) && Number.isFinite(height);
  detail.replaceChildren(heading, element('p', resized ? `${operation} · ${width} × ${height} px` : operation, 'hint'));
  const frame = $('crop-frame');
  frame.removeAttribute('viewBox');
  if (fix.method === 'CROP') {
    const { width: w, height: h } = image.metrics || {};
    const box = fix.cropFrame;
    if (Array.isArray(box) && box.length === 4 && box.every(Number.isFinite) &&
        box[0] >= 0 && box[1] >= 0 && box[2] <= w && box[3] <= h && box[2] > box[0] && box[3] > box[1]) {
      frame.setAttribute('viewBox', `0 0 ${w} ${h}`);
      const rect = frame.querySelector('rect');
      for (const [key, value] of Object.entries({ x: box[0], y: box[1], width: box[2] - box[0], height: box[3] - box[1] })) {
        rect.setAttribute(key, value);
      }
    }
    detail.append(element('p', 'Trước khi đăng, xem lại bản cắt để chắc rằng toàn bộ sản phẩm còn trong ảnh.', 'hint repair-note'));
  } else if (fix.method === 'PAD' && findings.some(f => ['R03', 'R05', 'R06', 'R07'].includes(f.rule))) {
    detail.append(element('p', 'Viền đệm chỉ chỉnh tỉ lệ. Kết quả giữ các cảnh báo về chất lượng phần ảnh gốc.', 'hint repair-note'));
  }
  if (Array.isArray(fix.findings) && image.findings?.some(finding => finding.rule === 'R04') &&
      !findings.some(finding => finding.rule === 'R04')) {
    const ratio = width === height && resized ? ' 1:1' : resized && width * 4 === height * 3 ? ' 3:4' : '';
    detail.append(element('p', `R04 đã đạt tỉ lệ yêu cầu${ratio}.`, 'hint'));
  }
  if (findings.length) detail.append(findingList(findings));
  if (image.role === 'COVER' && findings.some(finding => finding.rule === 'R07' && finding.level === 'WARN')) {
    detail.append(element('p', 'R08 chưa được đánh giá vì nền rối. Nếu chụp quần áo, hãy trải phẳng hoặc treo áo, vuốt các nếp nhăn lớn rồi chụp trên nền trắng trơn.', 'hint repair-note'));
  }
}

function clearRepair() {
  repairRequest?.abort();
  repairRequest = undefined;
  if (repairPreviewUrl) URL.revokeObjectURL(repairPreviewUrl);
  repairPreviewUrl = undefined;
  $('repair-original-image').onerror = null;
  $('repair-original-image').removeAttribute('src');
  $('repair-original').hidden = true;
  $('repair-preview-image').removeAttribute('src');
  $('repair-download').removeAttribute('href');
  $('repair-download').removeAttribute('download');
  $('repair-download').hidden = true;
  $('repair-preview').hidden = true;
}

function showRepairOriginal(full, fallback, stillOpen) {
  const original = $('repair-original-image');
  const note = $('repair-original-note');
  const source = full || fallback;
  $('repair-original').hidden = false;
  $('repair-original-label').textContent = full ? 'Ảnh gốc' : fallback ? 'Ảnh gốc (thu nhỏ)' : 'Ảnh gốc';
  note.textContent = 'Ảnh gốc đã hết hạn lưu hoặc chưa tải được.';
  note.hidden = Boolean(source);
  original.hidden = !source;
  if (!source) {
    original.removeAttribute('src');
    return;
  }
  original.onerror = () => {
    if (stillOpen()) showRepairOriginal(null, original.src !== fallback ? fallback : null, stillOpen);
  };
  original.src = source;
}

async function openRepair(image, trigger) {
  const sessionId = current?.id;
  if (!sessionId) return;
  const dialog = $('repair-dialog');
  clearRepair();
  const controller = new AbortController();
  const { signal } = controller;
  repairRequest = controller;
  repairTrigger = trigger?.id;
  const stillOpen = () => dialog.open && repairRequest === controller && !signal.aborted;
  const original = previews.get(image.imageId);
  if (original) showRepairOriginal(original, null, stillOpen);
  $('repair-filename').textContent = image.fileName;
  $('repair-message').textContent = 'Đang tải ảnh xem trước…';
  renderRepairDetails(image);
  dialog.showModal();

  const download = $('repair-download');
  try {
    // Mở lại bản sửa luôn xin link mới, kể cả khi vào từ "Lô đã kiểm".
    const query = original ? '' : `?previews=1&original=${encodeURIComponent(image.imageId)}`;
    const data = await api(config, `/sessions/${sessionId}${query}`, signal);
    if (!stillOpen()) return;
    const item = data.images.find(img => img.imageId === image.imageId);
    if (!item) throw new Error('Ảnh này đã bị xóa khỏi lô.');
    if (hasRepair(item)) renderRepairDetails(item);
    if (!original) {
      const fallback = previewSource(item);
      const full = mediaUrl(item.originalUrl, ['/uploads/']) || mediaUrl(fallback, ['/uploads/']);
      showRepairOriginal(full?.href, fallback, stillOpen);
    }
    const url = mediaUrl(item.downloadUrl, ['/fixed/']);
    if (!url) throw new Error('Bản sửa đã hết hạn hoặc chưa sẵn sàng.');
    download.href = url.href;
    download.hidden = false;
    const jpeg = await fetchFixedJpeg(url.href, signal);
    if (!stillOpen()) return;
    repairPreviewUrl = URL.createObjectURL(jpeg);
    $('repair-preview-image').src = repairPreviewUrl;
    $('repair-preview').hidden = false;
    download.href = repairPreviewUrl;
    download.download = `seller-photo-qc-${image.imageId}-da-sua.jpg`;
    $('repair-message').textContent = '';
  } catch (error) {
    if (!stillOpen()) return;
    if (error.status === 401) showLogin(error.message);
    else {
      if ([403, 404, 410].includes(error.status)) {
        download.removeAttribute('href');
        download.hidden = true;
      }
      $('repair-message').textContent = download.hidden
        ? (error.message || 'Chưa tải được bản sửa. Hãy thử lại.')
        : 'Không xem trước được ảnh. Thử tải JPEG hoặc mở lại bản sửa.';
    }
  }
}

function repairAction(image) {
  const fix = image.fix;
  if (!fix || fix.state === 'NOT_NEEDED') return null;
  const panel = element('div', '', 'fixed-result');
  if (fix.state === 'UNAVAILABLE') {
    panel.append(element('p', fix.reason === 'storage_failed'
      ? 'Chưa lưu được bản sửa. Bạn có thể tải ảnh lên một lô mới để thử lại.'
      : 'Không có bản sửa tự động cho ảnh này.', 'hint'));
    return panel;
  }
  if (!hasRepair(image)) return null;
  const button = element('button', 'Xem ảnh đã sửa', 'button primary');
  button.type = 'button';
  button.id = `repair-action-${image.imageId}`;
  button.setAttribute('aria-haspopup', 'dialog');
  button.setAttribute('aria-label', `Xem ảnh đã sửa ${image.fileName}`);
  button.addEventListener('click', () => void openRepair(image, button));
  panel.append(button, repairStatus(fix));
  return panel;
}

$('repair-dialog').addEventListener('close', event => {
  // Nếu người dùng đã mở ảnh khác, sự kiện đóng của lượt trước không được hủy lượt mới.
  if (event.currentTarget.open) return;
  clearRepair();
  if (!$('results').hidden) $(repairTrigger)?.focus();
  repairTrigger = undefined;
});

function render(data) {
  if (!Array.isArray(data.images) || !Array.isArray(data.batchFindings)) {
    throw new Error('Dữ liệu kết quả chưa hợp lệ.');
  }
  const coverImage = data.images.find(image => image.role === 'COVER');
  current.names = new Map(data.images.map(image => [image.imageId, image.fileName]));
  current.name = data.batchName || coverImage?.fileName || data.images[0]?.fileName || 'Lô ảnh';
  $('current-batch-name').textContent = current.name;
  $('rename-batch').hidden = !data.imageCount;
  const delayed = new Set((data.missingImages || []).map(image => image.imageId));
  const done = data.status === 'DONE';
  const failed = data.images.filter(image => image.status === 'PENDING' && current.failedUploads?.has(image.imageId));
  if (current.failedUploads?.size > failed.length) {
    // Kết quả máy chủ đến muộn hoặc ảnh đã xóa thì bỏ lỗi tải lưu trên máy.
    current.failedUploads = new Set(failed.map(image => image.imageId));
    updateHistory(current.id, { failedUploads: [...current.failedUploads] });
  }
  $('upload-errors').hidden = failed.length === 0;
  $('upload-errors').textContent = failed.length
    ? `Chưa tải được: ${failed.map(image => image.fileName).join(', ')}. Tạo lô mới để gửi lại.` : '';
  const allFailed = failed.length > 0 && failed.length === data.imageCount;
  $('progress-label').textContent = done ? 'Đã kiểm xong' :
    allFailed ? 'Tải ảnh thất bại' :
      data.done + failed.length === data.imageCount ? 'Đã kiểm các ảnh tải được' : 'Đang xử lý ảnh';
  $('progress-count').textContent = `${data.done}/${data.imageCount} ảnh`;
  $('progress').max = data.imageCount || 1;
  $('progress').value = data.done;
  const summary = { ...data.summary };
  summary.PENDING = Math.max(0, (summary.PENDING || 0) - failed.length);
  $('summary').replaceChildren(...['PASS', 'WARN', 'FAIL', 'ERROR', 'PENDING']
    .filter(key => summary[key] > 0)
    .map(key => element('span', `${statuses[key]}: ${summary[key]}`, `chip ${key.toLowerCase()}`)));
  if (failed.length) $('summary').append(element('span', `Chưa tải lên: ${failed.length}`, 'chip warn'));
  const available = data.images.filter(hasRepair).length;
  const checked = data.images.filter(img => ['PASS', 'WARN', 'FAIL'].includes(img.status));
  let repairHint = '';
  if (available) {
    repairHint = `Có ${available} ảnh có bản sửa để xem và tải.`;
  } else if (done && checked.length) {
    repairHint = checked.some(img => img.fix)
      ? 'Lô này không có bản sửa tự động. Bản sửa chỉ được tạo cho lỗi tỉ lệ, khung ảnh bìa đủ điều kiện hoặc GPS.'
      : 'Lô này dùng kết quả cũ. Tải ảnh vào một lô mới để kiểm và tạo bản sửa.';
  }
  $('repair-summary').textContent = repairHint;
  $('repair-summary').hidden = !repairHint;
  $('cover-removed').hidden = !data.coverRemoved || !data.images.length;
  renderPendingDeletes(data.pendingDeletes || []);
  $('batch-panel').hidden = !done;
  $('batch-findings').replaceChildren(data.batchFindings.length ? findingList(data.batchFindings) :
    element('p', 'Lô ảnh này không có phát hiện cần lưu ý.'));
  const results = $('image-results');
  const previous = current.cards || new Map();
  const cards = new Map();
  let next = results.firstElementChild;
  for (const image of data.images) {
    // URL ký có thể đổi theo từng lượt. Tái dùng thẻ khi nội dung hiển thị vẫn giống nhau.
    const { previewUrl, downloadUrl, ...details } = image;
    const previewPath = mediaUrl(previewUrl, ['/thumbs/', '/uploads/'])?.pathname;
    const failedUpload = image.status === 'PENDING' && current.failedUploads?.has(image.imageId);
    const signature = JSON.stringify([details, previewPath, delayed.has(image.imageId), failedUpload]);
    const old = previous.get(image.imageId);
    if (old?.signature === signature) {
      cards.set(image.imageId, old);
      if (old.node !== next) results.insertBefore(old.node, next);
      next = old.node.nextElementSibling;
      continue;
    }
    const card = element('article', '', `panel result-card ${String(image.status || '').toLowerCase()}`);
    const heading = element('div', '', 'result-top');
    heading.append(resultThumbnail(image));
    const title = element('div', '', 'result-name');
    title.append(element('h3', image.fileName),
      element('p', image.role === 'COVER' ? 'Ảnh bìa' : 'Ảnh phụ', 'hint'));
    heading.append(title, element('span', failedUpload ? 'Chưa tải lên' : statuses[image.status],
      `chip ${failedUpload ? 'warn' : image.status?.toLowerCase()}`));
    card.append(heading);
    const repair = repairAction(image);
    if (repair) card.append(repair);
    if (image.status !== 'PENDING') card.append(photoActions(image));
    if (image.message) card.append(element('p', image.message));
    if (!failedUpload && image.status === 'PENDING' && delayed.has(image.imageId)) {
      card.append(element('p', 'Chưa nhận được kết quả cho ảnh này. Hệ thống vẫn có thể xử lý tiếp.', 'hint'));
    }
    if (image.findings?.length) card.append(findingList(image.findings));
    cards.set(image.imageId, { signature, node: card });
    results.insertBefore(card, next);
    if (old?.node === next) next = next.nextElementSibling;
    old?.node.remove();
  }
  while (next) {
    const after = next.nextElementSibling;
    next.remove();
    next = after;
  }
  current.cards = cards;
  if (done && !data.images.length) results.append(element('p', 'Lô này đã xóa hết ảnh.', 'hint'));
}

function mediaUrl(raw, prefixes) {
  if (!raw) return null;
  try {
    const url = new URL(raw);
    if (url.origin === new URL(config.uploadUrl).origin && !url.username && !url.password &&
        prefixes.some(prefix => url.pathname.startsWith(prefix))) return url;
  } catch { /* Link xem ảnh hợp lệ sẽ được API cấp lại khi cần. */ }
  return null;
}

function previewSource(image) {
  const local = previews.get(image.imageId);
  if (local) return local;
  const url = mediaUrl(image.previewUrl, ['/thumbs/', '/uploads/']);
  if (url) {
    const time = Date.now();
    const cached = remotePreviews.get(image.imageId);
    if (cached?.path === url.pathname && cached.until > time) return cached.url;
    const duration = Number(url.searchParams.get('X-Amz-Expires')) * 1000;
    remotePreviews.set(image.imageId, { path: url.pathname, url: url.href,
      until: time + Math.min(120000, duration - 15000) });
    return url.href;
  }
  return image.role === 'COVER' ? historyCover : undefined;
}

function resultThumbnail(image) {
  const canView = !['PENDING', 'ERROR'].includes(image.status) || previews.has(image.imageId);
  const frame = element(canView ? 'button' : 'span', '', 'result-thumb');
  if (canView) {
    frame.type = 'button';
    frame.title = 'Xem lại ảnh';
    frame.setAttribute('aria-label', `Xem ảnh ${image.fileName}`);
    frame.setAttribute('aria-haspopup', 'dialog');
    frame.addEventListener('click', () => void openCheckedPhoto(image));
  } else frame.setAttribute('aria-hidden', 'true');
  const placeholder = element('span', 'Ảnh', 'result-thumb-placeholder');
  frame.append(placeholder);
  const url = previewSource(image);
  if (!url) return frame;
  const preview = element('img', '', 'preview');
  preview.alt = '';
  preview.loading = 'lazy';
  preview.decoding = 'async';
  preview.referrerPolicy = 'no-referrer';
  preview.addEventListener('error', () => {
    remotePreviews.delete(image.imageId);
    if (image.role === 'COVER' && historyCover && preview.src !== historyCover) preview.src = historyCover;
    else { preview.remove(); placeholder.hidden = false; }
  });
  frame.append(preview);
  placeholder.hidden = true;
  preview.src = url;
  return frame;
}

async function openCheckedPhoto(image) {
  const session = current?.id;
  if (!session) return;
  photoRequest?.abort();
  const controller = new AbortController();
  photoRequest = controller;
  const { signal } = controller;
  const dialog = $('view-photo-dialog');
  const picture = $('view-photo-image');
  const note = $('view-photo-message');
  const repair = $('view-photo-repair');
  const isCurrent = () => dialog.open && photoRequest === controller && !signal.aborted;
  let fallback = previewSource(image);
  function display(url, text) {
    note.textContent = text;
    picture.hidden = !url;
    if (url) picture.src = url;
    else picture.removeAttribute('src');
  }
  picture.onerror = () => {
    if (!isCurrent()) return;
    if (fallback && picture.src !== fallback) display(fallback, 'Đang xem bản thu nhỏ.');
    else display(null, 'Ảnh xem trước đã hết hạn hoặc chưa tải được.');
  };
  $('view-photo-name').textContent = image.fileName;
  $('view-photo-footer').hidden = !hasRepair(image);
  repair.onclick = () => {
    dialog.close();
    void openRepair(image, $(`repair-action-${image.imageId}`));
  };
  const local = previews.get(image.imageId);
  display(local, local ? '' : 'Đang tải ảnh…');
  dialog.showModal();
  if (local) return;
  try {
    const data = await api(config, `/sessions/${session}?previews=1&original=${encodeURIComponent(image.imageId)}`, signal);
    if (!isCurrent()) return;
    const item = data.images.find(record => record.imageId === image.imageId);
    if (!item) { display(null, 'Ảnh này đã bị xóa khỏi lô.'); return; }
    fallback = mediaUrl(item.previewUrl, ['/thumbs/', '/uploads/'])?.href || fallback;
    const full = mediaUrl(item.originalUrl, ['/uploads/'])?.href;
    const thumbLabel = fallback && !mediaUrl(fallback, ['/uploads/']) ? 'Đang xem bản thu nhỏ.' : '';
    display(full || fallback, full ? '' : fallback ? thumbLabel : 'Ảnh gốc đã hết hạn lưu.');
  } catch (error) {
    if (!isCurrent()) return;
    if (error.status === 401) showLogin(error.message);
    else display(fallback, fallback ? 'Đang xem bản xem trước đã có.' : error.message);
  }
}

$('view-photo-dialog').addEventListener('close', event => {
  if (event.currentTarget.open) return;
  photoRequest?.abort();
  $('view-photo-image').removeAttribute('src');
  $('view-photo-repair').onclick = null;
});

function photoActions(image) {
  const actions = element('div', '', 'photo-actions');
  const rename = element('button', '✎', 'button secondary photo-pencil');
  rename.type = 'button';
  rename.title = 'Đổi tên ảnh';
  rename.setAttribute('aria-label', `Đổi tên ảnh ${image.fileName}`);
  rename.addEventListener('click', () => openPhotoEdit(image, 'PATCH'));
  const remove = element('button', 'Xóa ảnh', 'button secondary photo-delete');
  remove.type = 'button';
  remove.setAttribute('aria-label', `Xóa ảnh ${image.fileName}`);
  remove.addEventListener('click', () => openPhotoEdit(image, 'DELETE'));
  actions.append(rename, remove);
  return actions;
}

function openPhotoEdit(image, method) {
  if (!current) return;
  const batch = !image;
  photoEdit = { sessionId: current.id, imageId: image?.imageId, method, busy: false };
  const rename = method === 'PATCH';
  const input = $('photo-name');
  $('photo-edit-title').textContent = batch ? 'Đổi tên lô' : rename ? 'Đổi tên ảnh' : 'Xóa ảnh khỏi lô?';
  $('photo-name-field').textContent = batch ? 'Tên lô' : 'Tên ảnh';
  $('photo-edit-note').textContent = rename ? '' : `“${image.fileName}” và kết quả của ảnh sẽ bị xóa khỏi lô này.`;
  $('photo-name-field').hidden = input.hidden = !rename;
  input.value = batch ? current.name : rename ? image.fileName : '';
  input.required = rename;
  $('photo-edit-error').hidden = true;
  $('save-photo-edit').textContent = rename ? 'Lưu tên' : 'Xóa ảnh';
  $('photo-edit-dialog').showModal();
  if (rename) { input.focus(); input.select(); }
  else $('cancel-photo-edit').focus();
}

async function submitPhotoEdit(event) {
  event.preventDefault();
  const edit = photoEdit;
  if (!edit || edit.busy) return;
  const save = $('save-photo-edit'), cancel = $('cancel-photo-edit'), input = $('photo-name');
  const errorLine = $('photo-edit-error');
  const field = edit.imageId ? 'fileName' : 'batchName';
  const data = edit.method === 'PATCH' ? { [field]: input.value.trim() } : undefined;
  const path = `/sessions/${edit.sessionId}` + (edit.imageId ? `/images/${edit.imageId}` : '');
  edit.busy = save.disabled = cancel.disabled = true;
  errorLine.hidden = true;
  const signal = request.signal;
  try {
    await api(config, path, signal, data, edit.method);
    if (signal.aborted) return;
    if (edit.method === 'DELETE') {
      const original = previews.get(edit.imageId);
      if (original) URL.revokeObjectURL(original);
      previews.delete(edit.imageId);
      remotePreviews.delete(edit.imageId);
    }
    $('photo-edit-dialog').close();
    void poll(cancelRequest());
  } catch (error) {
    if (signal.aborted) return;
    if (error.status === 401) showLogin(error.message);
    else { errorLine.textContent = error.message || 'Chưa lưu được thay đổi.'; errorLine.hidden = false; }
  } finally {
    edit.busy = save.disabled = cancel.disabled = false;
  }
}

$('photo-edit-form').addEventListener('submit', submitPhotoEdit);
$('cancel-photo-edit').addEventListener('click', () => $('photo-edit-dialog').close());
$('photo-edit-dialog').addEventListener('cancel', event => { if (photoEdit?.busy) event.preventDefault(); });

function renderPendingDeletes(ids) {
  const panel = $('pending-photo-deletes');
  panel.hidden = !ids.length;
  panel.replaceChildren();
  if (!ids.length) return;
  const status = element('p', 'Đã xóa khỏi lô. Một số tệp vẫn đang chờ dọn.', 'hint');
  const retry = element('button', 'Thử dọn lại', 'button secondary');
  retry.type = 'button';
  retry.addEventListener('click', async () => {
    retry.disabled = true;
    const session = current.id, signal = request.signal;
    try {
      for (const id of ids) await api(config, `/sessions/${session}/images/${id}`, signal, undefined, 'DELETE');
      if (!signal.aborted) void poll(cancelRequest());
    } catch (error) {
      if (signal.aborted) return;
      if (error.status === 401) showLogin(error.message);
      else if (error.status === 404) void poll(cancelRequest());
      else status.textContent = 'Chưa dọn được tệp. Hãy thử lại.';
    } finally { retry.disabled = false; }
  });
  panel.append(status, retry);
}

function displayResults(count = 1) {
  screen('results');
  if (historyCover) URL.revokeObjectURL(historyCover);
  const previous = readHistory().find(item => item.id === current?.id);
  current.failedUploads = new Set(Array.isArray(previous?.failedUploads) ? previous.failedUploads : []);
  historyCover = previous?.thumb ? thumbnailUrl(previous.thumb) : undefined;
  $('current-batch-name').textContent = previous?.name || 'Lô ảnh';
  $('rename-batch').hidden = true;
  $('switch-batch').disabled = false;
  $('progress-label').textContent = 'Đang kiểm ảnh';
  $('progress-count').textContent = '';
  $('progress').max = count;
  $('progress').value = 0;
  $('progress-message').textContent = '';
  $('upload-errors').hidden = true;
  $('refresh').hidden = true;
  $('batch-panel').hidden = true;
  $('summary').replaceChildren();
  $('repair-summary').hidden = true;
  $('cover-removed').hidden = true;
  $('pending-photo-deletes').hidden = true;
  $('image-results').replaceChildren();
}

async function poll(signal) {
  const started = Date.now();
  const query = previews.size ? '' : '?previews=1';
  const path = `/sessions/${current.id}${query}`;
  $('refresh').hidden = true;
  $('progress-message').textContent = 'Hệ thống tự cập nhật trong khoảng 2 phút.';
  while (!signal.aborted) {
    try {
      const data = await api(config, path, signal);
      if (signal.aborted) return;
      if (data.coverRemoved && historyCover) {
        URL.revokeObjectURL(historyCover);
        historyCover = undefined;
      }
      render(data);
      if (data.imageCount || data.pendingDeletes?.length) {
        const changes = { count: data.imageCount, name: current.name };
        if (data.status === 'DONE') changes.summary = data.summary || {};
        if (data.coverRemoved) { changes.coverRemoved = true; changes.thumb = ''; }
        updateHistory(current.id, changes);
      }
      if (data.status === 'DONE') {
        if (!data.imageCount && !data.pendingDeletes?.length) {
          writeHistory(readHistory().filter(item => item.id !== current.id));
        }
        $('progress-message').textContent = '';
        return;
      }
      if (current.failedUploads?.size && data.images.every(image =>
        image.status !== 'PENDING' || current.failedUploads.has(image.imageId))) {
        $('progress-message').textContent = 'Bạn có thể cập nhật lại nếu ảnh vừa tải lên xuất hiện muộn.';
        break;
      }
      if (Date.now() - started >= 120000) {
        $('progress-message').textContent = 'Một số ảnh chưa có kết quả. Bạn có thể cập nhật lại sau.';
        break;
      }
    } catch (error) {
      if (signal.aborted) return;
      if (error.status === 401) { showLogin(error.message); return; }
      if (error.status === 404) {
        const gone = current?.id;
        writeHistory(readHistory().filter(item => item.id !== gone));   // lô đã hết hạn
        showSelection();
        message(error.message);
        return;
      }
      if (Date.now() - started >= 120000 || error.status === 403) {
        $('progress-message').textContent = error.status ? error.message : 'Kết nối gián đoạn. Hãy cập nhật lại.';
        break;
      }
      $('progress-message').textContent = 'Kết nối gián đoạn. Đang thử lại…';
    }
    await new Promise(resolve => setTimeout(resolve, 2000));
  }
  if (!signal.aborted) $('refresh').hidden = false;
}

async function submit(event) {
  event.preventDefault();
  if (uploading || !selected.length || $('submit').disabled) return;
  uploading = true;
  const signal = cancelRequest();
  const coverIndex = Math.max(0, selected.indexOf(cover));
  const files = selected.map(({ file, type }) => ({ name: file.name, size: file.size, type }));
  const fields = $('session-form').querySelectorAll('input, select, button');
  fields.forEach(node => { node.disabled = true; });
  $('submit').textContent = 'Đang tạo lô…';
  message();
  try {
    const created = await api(config, '/sessions', signal,
      { files, coverIndex, category: $('category').value, ratio: $('ratio').value });
    if (signal.aborted) return;
    if (!/^[a-f0-9]{32}$/.test(created.sessionId) || !Array.isArray(created.uploads) ||
        created.uploads.length !== files.length ||
        created.uploads.some((upload, index) => upload.imageId !== `i${index + 1}`)) {
      throw new Error('API chưa trả về danh sách tải ảnh hợp lệ.');
    }
    current = { id: created.sessionId };
    sessionStorage.setItem(LAST_SESSION, current.id);
    const coverFile = selected[coverIndex].file;
    writeHistory([{ id: created.sessionId, at: Date.now(), name: coverFile.name, count: files.length,
      thumb: '', summary: null }, ...readHistory().filter(item => item.id !== created.sessionId)]);
    const savedId = created.sessionId;
    const savedHistory = historyKey();
    void thumbnail(coverFile).then(thumb => {
      if (thumb && savedHistory === historyKey() && !readHistory().find(item => item.id === savedId)?.coverRemoved) {
        updateHistory(savedId, { thumb });
      }
    });
    displayResults(files.length);
    $('switch-batch').disabled = true;
    $('new-session').disabled = true;
    $('progress-label').textContent = 'Đang tải ảnh lên';
    $('progress-count').textContent = `0/${files.length} ảnh`;
    const photos = selected;
    selected = [];
    for (const [index, upload] of created.uploads.entries()) previews.set(upload.imageId, photos[index].url);
    let uploaded = 0;
    const failures = [];
    current.failedUploads = new Set();
    const failedUploads = current.failedUploads;
    // Tải theo nhóm nhỏ, chờ từng nhóm trước khi bắt đầu nhóm tiếp theo.
    for (let start = 0; start < photos.length && !signal.aborted; start += 3) {
      await Promise.all(photos.slice(start, start + 3).map(async ({ file }, offset) => {
        const upload = created.uploads[start + offset];
        try {
          await uploadImage(config, upload, file, signal);
          uploaded++;
        }
        catch {
          if (signal.aborted) return;
          failures.push(file.name);
          failedUploads.add(upload.imageId);
          updateHistory(created.sessionId, { failedUploads: [...failedUploads] });
        }
        if (signal.aborted) return;
        $('progress-count').textContent = `${uploaded}/${photos.length} ảnh đã tải`;
        $('progress').value = uploaded;
      }));
    }
    if (signal.aborted) return;
    $('switch-batch').disabled = false;
    if (failures.length) {
      $('upload-errors').textContent = `Chưa tải được: ${failures.join(', ')}. Tạo lô mới để gửi lại.`;
      $('upload-errors').hidden = false;
    }
    if (!uploaded) {
      $('progress-label').textContent = 'Tải ảnh thất bại';
      $('refresh').hidden = false;
      return;
    }
    $('progress-label').textContent = 'Đang xử lý ảnh';
    $('progress-count').textContent = '';
    $('progress').value = 0;
    void poll(signal);
  } catch (error) {
    if (signal.aborted) return;
    if (error.status === 401) showLogin(error.message);
    else message(error.message || 'Chưa tạo được phiên kiểm ảnh. Hãy thử lại.');
  } finally {
    uploading = false;
    $('new-session').disabled = false;
    $('submit').textContent = 'Kiểm tra ảnh';
    fields.forEach(node => { node.disabled = false; });
    $('submit').disabled = selected.length === 0;
  }
}

$('photos').addEventListener('change', event => choose([...event.target.files]));
for (const type of ['dragover', 'dragleave', 'drop']) {
  $('dropzone').addEventListener(type, event => {
    event.preventDefault();
    $('dropzone').classList.toggle('dragging', type === 'dragover');
    if (type === 'drop') choose([...event.dataTransfer.files]);
  });
}
$('session-form').addEventListener('submit', submit);
$('new-session').addEventListener('click', showSelection);
$('rename-batch').addEventListener('click', () => openPhotoEdit(null, 'PATCH'));
$('switch-batch').addEventListener('click', () => {
  renderHistory('switch-list');
  $('switch-dialog').showModal();
});
$('switch-dialog').addEventListener('close', event => {
  if (event.currentTarget.open) return;
  clearHistoryImages('switch-list');
  $('switch-list').replaceChildren();
});
// Bấm "Seller Photo QC" khi đã đăng nhập: về trang chủ (chọn ảnh + Lô đã kiểm), không tải lại kết quả cũ.
document.querySelector('.brand').addEventListener('click', event => {
  if (!accessToken() || !$('login').hidden || !$('boot').hidden) return;
  event.preventDefault();
  if (!uploading) showSelection();
});
$('refresh').addEventListener('click', () => { if (current) void poll(cancelRequest()); });
for (const [id, signUp] of [['sign-in', false], ['sign-up', true]]) {
  $(id).addEventListener('click', async () => {
    $('sign-in').disabled = $('sign-up').disabled = true;
    message();
    try { location.assign(await loginUrl(config, signUp)); }
    catch {
      message('Chưa mở được trang tài khoản. Hãy thử lại.');
      $('sign-in').disabled = $('sign-up').disabled = false;
    }
  });
}
window.addEventListener('pageshow', () => { $('sign-in').disabled = $('sign-up').disabled = false; });
$('sign-out').addEventListener('click', () => {
  sessionStorage.removeItem(LAST_SESSION);
  showLogin();
  location.assign(logoutUrl(config));
});

const callback = takeCallback();
try {
  config = await loadConfig();
  if (callback) await finishLogin(config, callback);
  if (!accessToken()) showLogin();
  else {
    const previous = sessionStorage.getItem(LAST_SESSION);
    if (previous && /^[a-f0-9]{32}$/.test(previous)) {
      openSession(previous);
    } else showSelection();
  }
} catch (error) {
  if (config) showLogin(error.message);
  else { $('boot').hidden = true; message('Chưa tải được cấu hình. Hãy tải lại trang.'); }
}
