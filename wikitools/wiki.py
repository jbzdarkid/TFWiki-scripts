from datetime import datetime, timedelta, timezone
from threading import Lock
from time import sleep
from re import finditer
import json
import logging

import requests

from .page import Page
from .file_dict import FileDict
from .empty_cache import EmptyCache

class TimeoutReached(Exception):
  pass

class Wiki:
  def __init__(self, api_url, user_agent=None, use_cache=True):
    self.api_url = api_url
    self.wiki_url = api_url.replace('api.php', 'index.php')
    self.lgtoken = None
    self.MAX_RETRIES = 5
    self.next_request = datetime.now(timezone.utc)
    self.lock = Lock()
    self.last_network_request_time = None

    self.logger = logging.getLogger(__name__)
    logging.basicConfig(filename='http.log', encoding='utf-8', level=logging.ERROR, format='%(asctime)s:%(message)s')

    if use_cache:
      self.page_text_cache = FileDict('cache/text')
      self.page_html_cache = FileDict('cache/html')
      self.page_link_cache = FileDict('cache/link')
      self.metadata_cache  = FileDict('cache/meta')
    else:
      self.page_text_cache = EmptyCache()
      self.page_html_cache = EmptyCache()
      self.page_link_cache = EmptyCache()
      self.metadata_cache  = EmptyCache()

    # As of MediaWiki 1.27, logging in and remaining logged in requires correct HTTP cookie handling by your client on all requests.
    self.session = requests.Session()
    if not user_agent:
      user_agent = 'TFWikiScripts (https://github.com/jbzdarkid/TFWiki-scripts, 1.0)'
    self.session.headers.update({'User-Agent': user_agent})

    self.get_namespaces()

  def __eq__(self, other):
    return self.api_url == other.api_url

  def retry(self, action):
    i = 0
    while True:
      with self.lock:
        if self.last_network_request_time and self.last_network_request_time < datetime.now(timezone.utc):
          raise TimeoutReached # Deadline passed; network requests can no longer be made.

        sleep_duration = (self.next_request - datetime.now(timezone.utc)).total_seconds()
        if sleep_duration > 0:
          sleep(sleep_duration)
        self.next_request = datetime.now(timezone.utc) + timedelta(milliseconds=10)

      # Release the lock before starting a network request so we don't include request duration as part of our sleep
      try:
        r = action()
        self.logger.error(f'{r.status_code} {r.request.method} {r.request.url} {len(r.request.body) if r.request.body else 0}')
        r.raise_for_status()
        return r
      except requests.RequestException as e:
        # Always reraise for unexpected status codes
        if e.response and e.response.status_code not in [429, 502, 503]:
          print(e)
          raise

        # For other status codes (or generic connection failures), allow a number of retries, sleeping between attempts
        i += 1
        sleep(1)
        if i > self.MAX_RETRIES:
          raise

  def get(self, action, **params):
    params.update({
      'action': action,
      'format': 'json',
    })
    r = self.retry(lambda: self.session.get(self.api_url, params=params))
    j = r.json()
    if 'warnings' in j:
      print(r.url + '\tWarning: ' + str(j['warnings']))
    return j

  def get_with_continue(self, action, entry_key, **kwargs):
    while True:
      data = self.get(action, **kwargs)
      if 'error' in data and data['error']['code'] == 'internal_api_error_DBConnectionError':
        continue # Some sort of transient wiki error. Just retry.
      if 'error' in data:
        print('Error: ' + str(data['error']))
        break

      if action in data and entry_key in data[action]:
        entries = data[action][entry_key]

        if isinstance(entries, list):
          for entry in entries:
            yield entry
        elif isinstance(entries, dict):
          for entry in entries.values():
            yield entry
      elif 'batchcomplete' not in data:
        print(f'Query "{action}" was not found in data. Did you mean one of these keys: {", ".join(data.keys())}')
        print(f'Entry key "{entry_key}" was not found in data[{action}]. Did you mean one of these keys: {", ".join(data[action].keys())}')
        raise ValueError('Could not parse API response.')

      if 'continue' in data:
        kwargs.update(data['continue'])
      else:
        break

  def get_html_with_continue(self, title, **params):
    params.update({
      'title': title,
      'limit': 500,
      'offset': 0,
    })
    while True:
      try:
        r = self.retry(lambda: self.session.get(self.wiki_url, params=params))
      except:
        yield '' # Not sure this is the best approach, but some reports return a 404 when there is no more data
        return
      if 'There are no results for this report.' in r.text:
        return

      yield r.text
      params['offset'] += params['limit']

  def post_with_login(self, action, files=None, **kwargs):
    if not self.lgtoken:
      return {'error': 'Not logged in'}
    kwargs.update({
      'lgtoken': self.lgtoken,
      'action': action,
      'format': 'json',
    })

    r = self.retry(lambda: self.session.post(self.api_url, data=kwargs, files=files))
    return r.json()

  def post_with_csrf(self, action, **kwargs):
    kwargs['token'] = self.get('query', meta='tokens')['query']['tokens']['csrftoken']
    return self.post_with_login(action, **kwargs)

  def get_namespaces(self):
    namespaces_json = self.metadata_cache.get('namespaces', None)
    content_namespaces_json = self.metadata_cache.get('content_namespaces', None)
    if namespaces_json and content_namespaces_json:
      self.namespaces = json.loads(namespaces_json)
      self.content_namespaces = json.loads(content_namespaces_json)
      return

    namespaces = {}
    content_namespaces = []
    for namespace in self.get_with_continue('query', 'namespaces',
      meta='siteinfo',
      siprop='namespaces'
    ):
      namespaces[namespace['*']] = namespace['id']
      if namespace['id'] >= 0:
        content_namespaces.append(namespace['*'])
    namespaces['*'] = '*' # 'All', in many queries
    namespaces['Main'] = namespaces['']
    if 'Team Fortress Wiki' in namespaces:
      namespaces['TFW'] = namespaces['Team Fortress Wiki']

    self.metadata_cache.set('namespaces', json.dumps(namespaces))
    self.metadata_cache.set('content_namespaces', json.dumps(content_namespaces))
    self.namespaces = namespaces
    self.content_namespaces = content_namespaces

  def get_current_user(self):
    return self.get('query', meta='userinfo')['query']['userinfo']['name']

  def get_all_templates(self):
    for entry in self.get_with_continue('query', 'allpages',
      list='allpages',
      aplimit=500,
      apfilterredir='nonredirects', # Filter out redirects
      apnamespace=self.namespaces['Template'],
    ):
      yield Page(self, entry['title'], entry)

  def get_all_users(self):
    return self.get_with_continue('query', 'allusers',
      list='allusers',
      aulimit=500,
      auprop='editcount|registration',
      auwitheditsonly='true',
    )

  def get_all_pages(self, *, namespaces=None, redirects=False):
    if namespaces is None:
      namespaces = ['Main']
    redirect_filter = {
      False: 'nonredirects',
      True: 'redirects',
      'both': 'all',
    }[redirects]

    for namespace in namespaces:
      for entry in self.get_with_continue('query', 'pages',
        generator='allpages',
        gaplimit=500,
        gapnamespace=self.namespaces[namespace],
        gapfilterredir=redirect_filter,
        prop='info', # Includes last touched timestamp
      ):
        title = entry['title']
        if title.endswith('.js') or title.endswith('.css'):
          continue
        yield Page(self, title, entry)

  def get_all_categories(self, filter_redirects=True):
    for entry in self.get_with_continue('query', 'allpages',
      list='allpages',
      aplimit=500,
      apnamespace=self.namespaces['Category'],
      apfilterredir='nonredirects' if filter_redirects else None,
    ):
      yield Page(self, entry['title'], entry)

  def get_all_category_pages(self, category, *, namespaces=None):
    if namespaces is None:
      namespaces = ['Main']
    for namespace in namespaces:
      for entry in self.get_with_continue('query', 'categorymembers',
        list='categorymembers',
        cmlimit=500,
        cmtitle=category,
        cmprop='title', # Only return page titles, not page IDs
        cmnamespace=self.namespaces[namespace],
      ):
        yield Page(self, entry['title'], entry)

  def get_all_files(self):
    for entry in self.get_with_continue('query', 'pages',
      generator='allimages',
      gailimit=500,
      prop='duplicatefiles', # Include info about duplicates
    ):
      yield Page(self, entry['title'], entry)

  def get_user_contribs(self, username, starttime):
    for entry in self.get_with_continue('query', 'usercontribs',
      list='usercontribs',
      uclimit=500,
      ucstart=starttime.replace(tzinfo=None).isoformat(),
      ucend='now',
      ucdir='newer',
      ucuser=username,
      ucprop='ids|title', # Return the revision id (for diff links) and the page title
      ucshow='top', # Only show changes which are the most recent edit to avoid listing pages twice
    ):
      yield Page(self, entry['title'], entry)

  def get_recent_changes(self, starttime, *, namespaces=None):
    if namespaces is None:
      namespaces = ['*']
    for entry in self.get_with_continue('query', 'recentchanges',
      list='recentchanges',
      rclimit=500,
      rcstart=starttime.replace(tzinfo=None).isoformat(),
      rcend='now',
      rcdir='newer',
      rcshow='!bot', # Ignore bot changes by default
      rctoponly='true', # Only show changes which are the most recent edit to avoid listing pages twice
      rcnamespace='|'.join(str(self.namespaces[namespace]) for namespace in namespaces),
    ):
      yield Page(self, entry['title'], entry)

  def populate_touched_cache(self):
    # The AllPages API does not support multiple namespaces, so we need the full list here.
    for page in self.get_all_pages(namespaces=self.content_namespaces, redirects='both'):
      modified = datetime.fromisoformat(page.raw['touched'])
      self.page_html_cache.set_modified(page.url_title, modified)
      self.page_text_cache.set_modified(page.url_title, modified)
      self.page_link_cache.set_modified(page.url_title, modified)

  def get_all_unused_files(self):
    for html in self.get_html_with_continue('Special:UnusedFiles'):
      for m in finditer('<img alt="(.*?)"', html):
        yield m.group(1)

  def get_all_wanted_templates(self):
    for html in self.get_html_with_continue('Special:WantedTemplates'):
      for m in finditer('<a .*? class="new" .*?>(.*?)</a>', html):
        yield m.group(1)

  def login(self, username, password=None):
    print(f'Logging in as {username}...')
    self.lgtoken = self.get('query',
      meta='tokens',
      type='login',
    )['query']['tokens']['logintoken']

    if not password:
      import getpass
      password = getpass.getpass(f'Wiki password for {username}: ')

    data = self.post_with_login('login',
      lgname=username,
      lgpassword=password,
    )

    if data['login']['result'] == 'NeedToken':
      self.lgtoken = data['login']['token']
      data = self.post_with_login('login',
        lgname=username,
        lgpassword=password,
      )

    if data['login']['result'] != 'Success':
      print('Login failed: ' + data['login']['reason'])
      return False

    print(f'Successfully logged in as {username}')
    return True

  def email_user(self, user, title, message):
    data = self.post_with_csrf('emailuser', target=user, subject=title, text=message)
    if 'error' in data:
      print(data['error'])
    return data
