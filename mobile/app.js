(() => {
  'use strict';

  function initEvents() {
    const filters = document.getElementById('event-filters');
    const total = document.getElementById('filter-count');
    const empty = document.getElementById('empty-events');
    if (!filters || !total || !empty) return;

    const buttons = filters.querySelectorAll('[data-filter]');
    const groups = document.querySelectorAll('[data-date-group]');
    function applyFilter(category) {
      let visibleTotal = 0;
      groups.forEach(group => {
        let count = 0;
        group.querySelectorAll('[data-category]').forEach(item => {
          item.hidden = category !== 'all' && item.dataset.category !== category;
          if (!item.hidden) count++;
        });
        group.hidden = count === 0;
        const label = group.querySelector('[data-group-count]');
        if (label) label.textContent = `${count} 条`;
        visibleTotal += count;
      });
      buttons.forEach(button => {
        button.setAttribute('aria-pressed', String(button.dataset.filter === category));
      });
      total.textContent = `${visibleTotal} 条`;
      empty.hidden = visibleTotal !== 0;
    }
    buttons.forEach(button => {
      button.addEventListener('click', () => applyFilter(button.dataset.filter));
    });
    applyFilter('all');
    filters.hidden = false;
  }

  function initCare() {
    const plan = document.getElementById('care-plan');
    const progress = document.getElementById('care-progress');
    const reset = document.getElementById('reset-plan');
    if (!plan || !progress || !reset) return;

    const tasks = plan.querySelectorAll('input[type="checkbox"]');
    function renderProgress() {
      let completed = 0;
      tasks.forEach(task => {
        if (task.checked) completed++;
        const status = task.closest('label')?.querySelector('[data-task-status]');
        if (status) status.textContent = task.checked ? '已完成' : '待完成';
      });
      progress.textContent = `${completed} / ${tasks.length}`;
    }
    function restoreExample() {
      tasks.forEach(task => { task.checked = task.defaultChecked; });
      renderProgress();
    }
    restoreExample();
    tasks.forEach(task => {
      task.addEventListener('change', renderProgress);
      task.disabled = false;
    });
    reset.addEventListener('click', restoreExample);
    reset.hidden = false;
  }

  initEvents();
  initCare();
})();
