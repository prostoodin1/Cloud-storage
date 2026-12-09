from __future__ import annotations

import re

from PySide6.QtWidgets import QLineEdit, QListWidget, QPushButton, QVBoxLayout

from cloud_storage.core.network_directory import parse_network_code, public_origin
from cloud_storage.core.network_publisher import MembershipStore, directory_request
from cloud_storage.network_codes import registration_code, unpack_code
from cloud_storage.ui.onboarding import AsyncDialog, note


def parse_invitation(code):
    if code.startswith('CSJ1.'):
        values = unpack_code(code, 'CSJ1', {'n', 's', 'a'})
        registration_code(values['n'], values['s'], values['a'])
        group, token = parse_network_code(values['n'])
        return group, token, values['s'], values['a']
    group, token = parse_network_code(code)
    return group, token, '', ''


def fetch_servers(code):
    group, token, invited, signup = parse_invitation(code)
    result = directory_request(f'/v1/directory/networks/{group}/servers', token=token)
    servers = result.get('servers')
    if result.get('network_id') != group or not isinstance(servers, list) or len(servers) > 32:
        raise ValueError('Некорректный ответ каталога')
    seen = set()
    for server in servers:
        identifier = server.get('id', '')
        if not re.fullmatch(r'[a-f0-9]{32}', identifier) or identifier in seen:
            raise ValueError('Некорректный список серверов')
        seen.add(identifier)
        public_origin(server['url'])
        if not isinstance(server.get('online'), bool) or not isinstance(server.get('name'), str) or len(server['name']) > 80:
            raise ValueError('Некорректный список серверов')
        server['network_id'] = group
        server['signup'] = signup if identifier == invited else ''
    return result


def fetch_public_servers():
    result = directory_request('/v1/public/servers')
    rows = result.get('servers')
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError('Некорректный список серверов')
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not re.fullmatch(r'[a-f0-9]{32}', row.get('id', '')) or row['id'] in seen:
            raise ValueError('Некорректный сервер')
        row['url'] = public_origin(row['url'])
        if not isinstance(row.get('name'), str) or len(row['name']) > 80 or not isinstance(row.get('online'), bool):
            raise ValueError('Некорректный сервер')
        row['network_id'] = 'public'
        row['signup'] = ''
        seen.add(row['id'])
    return rows


class DirectoryDialog(AsyncDialog):
    def __init__(self, data_directory, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Выбрать сервер')
        self.setMinimumSize(550, 460)
        self.store = MembershipStore(data_directory / 'client-network.bin')
        self.selected = None
        self.servers = []
        layout = QVBoxLayout(self)
        layout.addWidget(note('Вставьте приглашение от владельца. Список доступен из любой сети, адрес сервера вводить не нужно.'))
        self.code = QLineEdit()
        self.code.setMaxLength(2048)
        self.code.setPlaceholderText('CSN1.… или CSJ1.…')
        layout.addWidget(self.code)
        self.refresh = QPushButton('Присоединиться / обновить список')
        self.refresh.clicked.connect(self.load)
        layout.addWidget(self.refresh)
        self.network = note('')
        layout.addWidget(self.network)
        self.list = QListWidget()
        layout.addWidget(self.list)
        self.choose = QPushButton('Выбрать сервер')
        self.choose.clicked.connect(self.select)
        layout.addWidget(self.choose)
        layout.addWidget(self.error)
        layout.addWidget(self.progress)
        try:
            saved = self.store.load().get('code', '')
            if saved:
                self.code.setText(saved)
                self.load()
        except Exception:
            self.error.setText('Приглашение не удалось восстановить. Вставьте его повторно.')

    def load(self):
        if self.busy:
            return
        code = self.code.text().strip()
        self.perform(lambda: fetch_servers(code), lambda result: self.loaded(result, code))

    def loaded(self, result, code):
        self.code.setEnabled(True)
        self.store.save({'code': code})
        self.network.setText(str(result.get('name', 'Закрытая сеть')))
        self.servers = result['servers']
        self.list.clear()
        for server in self.servers:
            self.list.addItem(server['name'] + (' — в сети' if server['online'] else ' — выключен'))
        if not self.servers:
            self.error.setText('Серверов пока нет. Владелец должен завершить настройку в Server Manager.')

    def select(self):
        if self.busy:
            return
        row = self.list.currentRow()
        if row < 0:
            self.error.setText('Выберите сервер из списка.')
            return
        server = self.servers[row]
        if not server['online']:
            self.error.setText('Сервер выключен. Попросите владельца включить его.')
            return
        self.selected = server
        self.accept()
