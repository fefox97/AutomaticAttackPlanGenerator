'use strict';

for (const modal of document.querySelectorAll('#catalogEntryEdit, #catalogEntryDelete')) {
    const form = modal.querySelector('form');
    const submit = form.querySelector('button[type="submit"]');
    modal.addEventListener('show.bs.modal', event => {
        form.reset();
        submit.disabled = true;
        const raw = event.relatedTarget?.dataset.entry;
        if (!raw) {
            event.preventDefault();
            return;
        }
        let entry;
        try {
            entry = JSON.parse(raw);
        } catch {
            event.preventDefault();
            return;
        }
        form.elements.namedItem('entry_id').value = entry.id;
        form.elements.namedItem('revision').value = entry.revision;
        const displayId = modal.querySelector('[data-entry-id]');
        if (displayId.matches('input')) displayId.value = entry.id;
        else displayId.textContent = entry.id;
        const name = modal.querySelector('[data-entry-name]');
        if (name) name.textContent = entry.name;
        if (!name) {
            for (const [field, value] of Object.entries(entry.values)) {
                const input = form.elements.namedItem(field);
                if (input) input.value = value == null ? '' : (typeof value === 'object' ? JSON.stringify(value) : String(value));
            }
        }
        submit.disabled = Boolean(name && entry.delete_reason);
    });
    modal.addEventListener('hidden.bs.modal', () => {
        form.reset();
        submit.disabled = true;
    });
}
