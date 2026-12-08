{
    'name': 'Bindery',
    'summary': 'Generic synchronisation between Odoo and external systems through the Bindery gate',
    'version': '17.0.1.0.0',
    'category': 'Technical',
    'author': 'Globalist Technology',
    'website': 'https://gb-technology.com',
    'license': 'LGPL-3',
    'depends': [
        'base',
    ],
    'data': [
        'security/ir.model.access.csv',
        'data/ir_cron_data.xml',
        'views/bindery_backend_views.xml',
        'views/bindery_model_map_views.xml',
        'views/bindery_field_map_views.xml',
        'views/bindery_binding_views.xml',
        'views/bindery_event_views.xml',
        'views/bindery_menus.xml',
    ],
    'installable': True,
    'application': True,
}
