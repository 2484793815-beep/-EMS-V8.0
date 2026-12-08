(() => {
  'use strict';
  const card = document.querySelector('#photos');
  if (!card) return;
  const grid = card.querySelector('.photo-grid');
  const input = card.querySelector('input');
  const pick = card.querySelector('[data-photo="pick"]');
  const clear = card.querySelector('[data-photo="clear"]');
  const feedback = card.querySelector('[role="status"]');
  const dialog = card.querySelector('dialog');
  const preview = dialog.querySelector('img');
  const photos = new Map();
  const limit = 8;
  let db, opener, busy = false;
  const note = card.querySelector('[data-photo="storage"]');
  const limits = note.textContent;

  function fallback() {
    db?.close();
    db = null;
    note.textContent = `${limits} 当前浏览器不支持本地保存，刷新后会清空本次临时添加的照片。`;
  }
  function openDB() {
    return new Promise((resolve, reject) => {
      const req = indexedDB.open('ems-mobile', 1);
      req.onupgradeneeded = () => req.result.createObjectStore('photos', {keyPath: 'id'});
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
      req.onblocked = () => reject(new Error('blocked'));
    });
  }
  function transaction(mode, action) {
    return new Promise((resolve, reject) => {
      const tx = db.transaction('photos', mode);
      const request = action(tx.objectStore('photos'));
      tx.oncomplete = () => resolve(request.result);
      tx.onabort = tx.onerror = () => reject(tx.error);
    });
  }
  function addCard(record) {
    const url = URL.createObjectURL(record.blob);
    const tile = document.createElement('div');
    const view = document.createElement('button');
    view.type = 'button';
    view.className = 'photo-view';
    view.setAttribute('aria-label', `查看 ${record.name}`);
    const image = new Image();
    image.alt = record.name;
    image.src = url;
    const caption = document.createElement('span');
    caption.textContent = '查看';
    view.append(image, caption);
    view.onclick = () => {
      opener = view;
      dialog.querySelector('strong').textContent = record.name;
      preview.src = url;
      preview.alt = record.name;
      dialog.showModal();
    };
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.textContent = '移除';
    remove.setAttribute('aria-label', `移除 ${record.name}`);
    remove.onclick = () => removePhotos(record.id);
    tile.append(view, remove);
    grid.append(tile);
    photos.set(record.id, {url, tile});
  }
  function update() {
    card.querySelector('.photo-empty').hidden = photos.size > 0;
    clear.hidden = photos.size === 0;
    pick.disabled = busy;
  }
  async function removePhotos(id) {
    if (busy || (id == null && !confirm('清空这台设备上保存的全部环境照片？'))) return;
    busy = true;
    try {
      if (db) await transaction('readwrite', store => id == null ? store.clear() : store.delete(id));
      for (const [key, item] of photos) {
        if (id != null && key !== id) continue;
        URL.revokeObjectURL(item.url);
        item.tile.remove();
        photos.delete(key);
      }
      feedback.textContent = id == null ? '已清空照片。' : '已移除一张照片。';
    } catch { feedback.textContent = '删除失败，请重试。'; }
    finally { busy = false; update(); pick.focus(); }
  }
  async function addFiles(files) {
    if (busy) return;
    busy = true;
    update();
    let added = 0;
    const errors = [];
    try {
      for (const file of files) {
        if (photos.size >= limit) { errors.push('最多可添加 8 张照片。'); break; }
        if (!file.type.startsWith('image/')) { errors.push(`${file.name} 不是图片。`); continue; }
        if (file.size > 5 * 1024 * 1024) { errors.push(`${file.name} 超过 5 MB。`); continue; }
        const test = new Image();
        const url = URL.createObjectURL(file);
        try { test.src = url; await test.decode(); }
        catch { errors.push(`${file.name} 无法解码为图片。`); continue; }
        finally { URL.revokeObjectURL(url); }
        const id = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
        const record = {id, blob: file, name: file.name, addedAt: Date.now()};
        if (db) {
          try {
            // Recheck within the write transaction in case another tab added photos.
            let full = false;
            await transaction('readwrite', store => {
              const count = store.count();
              count.onsuccess = () => { if (count.result < limit) store.add(record); else full = true; };
              return count;
            });
            if (full) { errors.push('已保存 8 张照片，刷新后可查看。'); break; }
          } catch {
            note.textContent = `${limits} 当前浏览器无法保存新照片，本次临时添加的照片会在刷新后清空。`;
          }
        }
        addCard(record);
        added++;
      }
      feedback.textContent = [`已添加 ${added} 张。`, ...errors].join(' ');
    } finally { busy = false; input.value = ''; update(); }
  }
  pick.onclick = () => input.click();
  input.onchange = () => addFiles(Array.from(input.files));
  clear.onclick = () => removePhotos(null);
  dialog.querySelector('button').onclick = () => dialog.close();
  dialog.onclose = () => { preview.removeAttribute('src'); opener?.focus(); };
  window.addEventListener('pagehide', event => {
    if (!event.persisted) for (const item of photos.values()) URL.revokeObjectURL(item.url);
  });
  (async () => {
    try {
      db = await openDB();
      const records = await transaction('readonly', store => store.getAll());
      records.sort((a, b) => a.addedAt - b.addedAt).forEach(addCard);
    } catch { fallback(); }
    update();
  })();
})();
