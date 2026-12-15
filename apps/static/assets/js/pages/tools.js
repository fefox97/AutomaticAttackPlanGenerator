var tool_catalog = undefined;
var default_shown_columns = undefined;

$(window).on('load', function() {
    
    tool_catalog = $('#toolsCatalogTable').DataTable({
        "paging": false,
        "ordering": true,
        "order": [[ 0, "asc" ]],
        "colReorder": true,
        dom: 'Bfrtip',
        searchPane: true,
        "scrollX": true,
        "scrollY": "50vh",
        "scrollCollapse": true,
        autoWidth: true,
        responsive: true,
        stateSave: true,
        fixedColumns: {
            left: 1
        },
        columnDefs: [
            {
                targets: '.catalog-entry-actions',
                orderable: false,
                searchable: false,
                searchPanes: { show: false },
            },
            {
                targets: 0,
                className: 'noVis',
                width: '120px',
            },
            {
                targets: [0, 2, 3],
                searchPanes: {
                    show: false,
                },
            },
            {
                targets: [1],
                searchPanes: {
                    show: true,
                },
            },
        ],
        buttons: [
            {
                extend: 'colvis',
                columns: ':not(.noVis, .catalog-entry-actions)'
            },
            'searchPanes',
        ],
        initComplete: function () {
            // Add search bar for each column
            this.api().columns().every(function () {
                let column = this;
                if (column.header().classList.contains('catalog-entry-actions')) {
                    if (!column.visible()) column.visible(true);
                    return;
                }
                let title = column.footer().textContent;

                // Create input element
                let input = document.createElement('input');
                input.placeholder = "Filter by " + title;
                input.className = 'form-control';
                column.footer().replaceChildren(input);

                // Event listener for user input
                input.addEventListener('keyup', () => {
                    if (column.search() !== this.value) {
                        column.search(input.value, false, true, true).draw();
                    }
                });
            });
            this.api().draw();
        }
    });

});

$(document).ready(function() {
    
});
