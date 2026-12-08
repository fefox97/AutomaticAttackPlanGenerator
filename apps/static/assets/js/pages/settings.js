$(document).ready(function() {
    $("#editSettingModal").on('show.bs.modal', function(e) {
        setting_name = e.relatedTarget.dataset['bsSettingName'];
        setting_key = e.relatedTarget.dataset['bsSettingKey'];
        setting_value = e.relatedTarget.dataset['bsSettingValue'];
        if (setting_value.length > 100) {
            $('#editSettingValue').attr('rows', '6');
        }else{
            $('#editSettingValue').attr('rows', '1');
        }
        $('#editSettingName').text(setting_name);
        $('#editSettingKey').val(setting_key);
        $('#editSettingValue').val(setting_value);
        $('#editMacmModal').modal('show');
    });
    $("#editSettingSubmit").click(function() {
        setting_key = $('#editSettingKey').val();
        setting_value = $('#editSettingValue').val();
        editSetting(setting_key, setting_value, $('#editSettingModal'));
    }
    );

    $('#broadcastMessageForm').on('submit', function(e) {
        e.preventDefault();
        sendBroadcastMessage();
    });

    $('#deleteWikiSubmit').click(function() {
        $('#deleteWikiModal').modal('hide');
        deleteWiki();
    });
});

function reloadDatabases(database) {
    let button = '#Reload'+database;
    $(button).addClass('btn-loading');
    $.ajax({
        url: '/api/reload_databases',
        type: 'POST',
        data: {
            'database': database,
        }
    }).done(function(response) {
        showModal("Success", response, null, true);
        $(button).removeClass('btn-loading');
    }).fail(function(response) {
        console.error(response.status);
        showError(response.status, autohide = true);
        $(button).removeClass('btn-loading');
    });
}

function uploadExcel() {
    var file = $('#excelFile')[0].files[0];
    var formData = new FormData();
    formData.append('file', file);
    $.ajax({
        url: '/api/upload_excel',
        type: 'POST',
        data: formData,
        processData: false,
        contentType: false,
    }).done(function(response) {
        showModal("Success", response, null, true);
    }).fail(function(response) {
        showError(response.status, autohide = true);
    });
}

function downloadExcel() {
    fetch('/api/download_excel', {
        method: 'POST'
    }).then(response => {
        const header = response.headers.get('Content-Disposition');
        const parts = header.split(';');
        filename = parts[1].split('=')[1];
        return response;
    }
    )
    .then(response => 
        response.blob()
    )
    .then(blob => {
        const url = window.URL.createObjectURL(new Blob([blob]));
        const link = document.createElement('a');
        link.href = url;
        link.setAttribute('download', filename);
        document.body.appendChild(link);
        link.click();
        link.parentNode.removeChild(link);
    })
    .then(_ => {
        showModal("Excel Download", filename + " downloaded successfully", null, autohide = true)
    })
    .catch(error => {
        showModal("Excel Download", "Error downloading the file!", null, autohide = true)
    });
}

function test(){
    $.ajax({
        url: '/api/test',
        type: 'POST',
    }).done(function(response) {
        showModal("Success", response);
    }).fail(function(response) {
        showError(response.status, autohide = true);
    });
}

function editSetting(SettingKey, SettingValue, settingModal) {
    $.ajax({
        url: '/api/edit_setting',
        type: 'POST',
        data: {
            key: SettingKey,
            value: SettingValue,
        },
        success: function(response) {
            location.reload();
        },
        error: function(response) {
            settingModal.modal('hide');
            showModal("Update failed", JSON.parse(response.responseText));
        }
    })
}

function retrieveWiki() {
    let button = '#RetrieveWikiPages';
    $(button).addClass('btn-loading');
    $.ajax({
        url: '/api/retrieve_wiki',
        type: 'GET',
    }).done(function(response) {
        showModal("Wiki Pages", response.message, '<i class="fa fa-info"</i>', autohide=true);
        $(button).removeClass('btn-loading');
    }).fail(function(response) {
        showError(response.status, autohide = true);
        $(button).removeClass('btn-loading');
    });
}

function deleteWiki() {
    let button = '#DeleteWikiPages';
    $(button).addClass('btn-loading');
    $.ajax({
        url: '/api/delete_wiki',
        type: 'GET',
    }).done(function(response) {
        showModal("Wiki Pages", response.message, '<i class="fa fa-info"</i>', autohide=true);
        $(button).removeClass('btn-loading');
    }).fail(function(response) {
        showError(response.status, autohide = true);
        $(button).removeClass('btn-loading');
    });
}

function sendBroadcastMessage() {
    console.log("Invio del messaggio di broadcast...");
    let title = $('#broadcastMessageTitle').val();
    let content = $('#broadcastMessageContent').val();
    let link_name = $('#broadcastMessageLinkName').val();
    let link_url = $('#broadcastMessageLinkURL').val();
    $.ajax({
        url: '/api/broadcast_message',
        type: 'POST',
        data: {
            title: title,
            content: content,
            link_name: link_name,
            link_url: link_url,
        }
    }).done(function(response) {
        $('#broadcastMessageModal').modal('hide');
        showModal("Broadcast Message", response.message, '<i class="fa fa-info"</i>', autohide=true);
    }).fail(function(response) {
        $('#broadcastMessageModal').modal('hide');
        showModal("Broadcast Message", JSON.parse(response.responseText), '<i class="fa fa-info"</i>', autohide=true);
    });
}

$(function () {
    const form = document.getElementById('catalogWorkbookForm');
    if (!form) return;
    const status = document.getElementById('catalogWorkbookStatus');
    const button = form.querySelector('button[type="submit"]');
    form.addEventListener('submit', async (event) => {
        event.preventDefault();
        const data = new FormData(form);
        button.disabled = true;
        status.textContent = 'Checking the workbook…';
        async function sendWorkbook() {
            const response = await fetch(form.action, {method: 'POST', body: data});
            if (!(response.headers.get('Content-Type') || '').includes('application/json')) {
                throw new Error('The server could not process the import. Check your session and file size.');
            }
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || 'The import failed.');
            return result;
        }
        try {
            const preview = await sendWorkbook();
            const changes = Object.entries(preview.summary).filter(([, counts]) => counts.added || counts.updated);
            if (!changes.length) {
                status.textContent = 'No changes to import.';
                return;
            }
            const details = changes.map(([name, counts]) =>
                name + ': ' + counts.added + ' added, ' + counts.updated + ' updated'
            ).join('\n');
            if (!window.confirm('Apply these catalog changes?\n\n' + details + '\n\nNo entries will be deleted.')) {
                status.textContent = 'Import canceled. No changes were saved.';
                return;
            }
            data.set('preview_token', preview.preview_token);
            await sendWorkbook();
            status.textContent = 'Catalogs imported. ' + details.replace(/\n/g, '; ');
        } catch (error) {
            status.textContent = error.message;
        } finally {
            button.disabled = false;
        }
    });
});
