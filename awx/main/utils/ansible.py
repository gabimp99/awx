# Copyright (c) 2017 Ansible by Red Hat
# All Rights Reserved.

# Python
import codecs
import re
import os
import logging
import posixpath
from configparser import ConfigParser

# Django
from django.utils.encoding import smart_str

# GitPython
import git
from gitdb.exc import BadName

logger = logging.getLogger('awx.main.utils.ansible')


__all__ = ['skip_directory', 'could_be_playbook', 'could_be_inventory', 'get_playbooks_from_git']


valid_playbook_re = re.compile(r'^\s*?-?\s*?(?:hosts|(ansible\.builtin\.)?include|(ansible\.builtin\.)?import_playbook):\s*?.*?$')
valid_inventory_re = re.compile(r'^[a-zA-Z0-9_.=\[\]]')


def skip_directory(relative_directory_path):
    path_elements = relative_directory_path.split(os.sep)
    # Exclude files in a roles subdirectory.
    if 'roles' in path_elements:
        return True
    # Filter files in a tasks subdirectory.
    if 'tasks' in path_elements:
        return True
    for element in path_elements:
        # Do not include dot files or dirs
        if element.startswith('.'):
            return True
    # Exclude anything inside of group or host vars directories
    if 'group_vars' in path_elements or 'host_vars' in path_elements:
        return True
    return False


def looks_like_playbook(lines):
    # Filter files that do not have either hosts or top-level
    # includes. Use regex to allow files with invalid YAML to
    # show up.
    for n, line in enumerate(lines):
        if valid_playbook_re.match(line):
            return True
        # Any YAML file can also be encrypted with vault;
        # allow these to be used as the main playbook.
        elif n == 0 and line.startswith('$ANSIBLE_VAULT;'):
            return True
    return False


def could_be_playbook(project_path, dir_path, filename):
    if os.path.splitext(filename)[-1] not in ['.yml', '.yaml']:
        return None
    playbook_path = os.path.join(dir_path, filename)
    try:
        with codecs.open(playbook_path, 'r', encoding='utf-8', errors='ignore') as f:
            if not looks_like_playbook(f):
                return None
    except IOError:
        return None
    return os.path.relpath(playbook_path, smart_str(project_path))


def _get_git_commit(repo, reference):
    # Same order as the git module of Ansible. Local branches are not considered
    # because they can be leftovers of previous updates.
    candidates = [f'refs/remotes/origin/{reference}', f'refs/tags/{reference}']
    if reference.startswith('refs/') or re.fullmatch(r'[0-9a-fA-F]{4,64}', reference):
        candidates.append(reference)
    for candidate in candidates:
        try:
            return repo.commit(candidate)
        except (BadName, ValueError, git.GitCommandError):
            continue
    return None


def get_git_revision(project_path, reference):
    """
    Commit of a branch, tag or commit that was already fetched, or None if it does not exist.
    """
    with git.Repo(smart_str(project_path)) as repo:
        commit = _get_git_commit(repo, reference)
        return commit.hexsha if commit else None


def _follow_git_link(tree, item):
    """
    Returns the file or directory that a symbolic link points to, or None if it is not in the repository.
    """
    for _ in range(5):  # it could be a loop
        if item.type != 'blob' or item.mode != item.link_mode:
            return item
        target = posixpath.normpath(posixpath.join(posixpath.dirname(item.path), item.data_stream.read().decode('utf-8', errors='ignore')))
        try:
            item = tree if target == '.' else tree / target
        except KeyError:
            break
    return None


def get_playbooks_from_git(project_path, reference, submodule_playbooks=(), follow_links=False):
    """
    List the playbooks of a branch, tag or commit that was already fetched, without
    checking it out. Returns None if it does not exist.

    The content of submodules is not in the repository, so for those the best guess is
    to use the ones in submodule_playbooks, which are the ones that are checked out.

    Playbooks that are links are always included, follow_links is for links to directories.
    """
    results = []

    def add_playbook(tree, item, path):
        if posixpath.splitext(path)[-1] in ('.yml', '.yaml') and not skip_directory(posixpath.dirname(path)):
            target = _follow_git_link(tree, item)
            if target is not None and target.type == 'blob':
                if looks_like_playbook(target.data_stream.read().decode('utf-8', errors='ignore').splitlines()):
                    results.append(smart_str(path))

    with git.Repo(smart_str(project_path)) as repo:
        commit = _get_git_commit(repo, reference)
        if commit is None:
            return None
        for item in commit.tree.traverse():
            if item.type == 'submodule':
                results.extend(playbook for playbook in submodule_playbooks if playbook.startswith(f'{item.path}/'))
            elif item.type == 'blob':
                add_playbook(commit.tree, item, item.path)
                if follow_links and item.mode == item.link_mode:
                    directory = _follow_git_link(commit.tree, item)
                    if directory is not None and directory.type == 'tree':
                        for child in directory.traverse():
                            if child.type == 'blob':
                                add_playbook(commit.tree, child, posixpath.join(item.path, posixpath.relpath(child.path, directory.path or '.')))
    return sorted(results, key=lambda x: x.lower())


def could_be_inventory(project_path, dir_path, filename):
    # Decisions based exclusively on filename
    inventory_path = os.path.join(dir_path, filename)
    inventory_rel_path = os.path.relpath(inventory_path, smart_str(project_path))
    suspected_ext = os.path.splitext(filename)[-1]
    if filename in ['inventory', 'hosts']:
        # Users commonly name their inventory files these names
        return inventory_rel_path
    elif suspected_ext == '.ini' or os.access(inventory_path, os.X_OK):
        # Files with any of these extensions are always included
        return inventory_rel_path
    elif '.' in suspected_ext:
        # If not using those extensions, inventory must have _no_ extension
        return None

    # Filter files that do not use a character set consistent with
    # Ansible inventory mainly
    matched = False
    try:
        # only read through first 10 lines for performance
        with open(inventory_path, encoding='utf-8', errors='ignore') as inv_file:
            for i, line in enumerate(inv_file):
                if i > 10:
                    break
                elif valid_inventory_re.match(line):
                    matched = True
                    break
    except IOError:
        return None
    if not matched:
        return None
    return inventory_rel_path


def read_ansible_config(project_path, variables_of_interest):
    fnames = ['/etc/ansible/ansible.cfg']
    if project_path:
        fnames.append(os.path.join(project_path, 'ansible.cfg'))
    values = {}
    try:
        parser = ConfigParser()
        parser.read(fnames)
        if 'defaults' in parser:
            for var in variables_of_interest:
                if var in parser['defaults']:
                    values[var] = parser['defaults'][var]
    except Exception:
        logger.exception('Failed to read ansible configuration(s) {}'.format(fnames))
    return values
