from collections import defaultdict
from re import search, match

from .utils import pagescraper_queue, time_and_date
from wikitools import wiki
from wikitools.page import Page

verbose = False
LANGS = ['en', 'ar', 'cs', 'da', 'de', 'es', 'fi', 'fr', 'hu', 'it', 'ja', 'ko', 'nl', 'no', 'pl', 'pt', 'pt-br', 'ro', 'ru', 'sv', 'tr', 'zh-hans', 'zh-hant']


def pagescraper(page, patches_per_page):
  text = page.get_wiki_text()

  patches = []
  depth = 0
  history_start = False
  for line in text.split('\n'):
    # There are some weird pages out there
    if search(r'{{[Uu]pdate[ _]history *\|', line):
      history_start = True
    if not history_start:
      continue

    # TODO: Sometimes patches are referenced in other patches, so for now, only include patches that have the bold (''') prefix.
    m = match(r"^'''{{[Pp]atch name\|(\d+)\|(\d+)\|(\d+)(.*?)}}(.*?)$", line)
    if m:
      args = {}
      if m.group(4):
        for arg in m.group(4)[1:].split('|'):
          if '=' in arg:
            key, value = arg.split('=', 1)
          else:
            key, value = (arg, '')
          args[key] = value

      # Note that some pages manually add "#2" after the patch names, so keep any trailing text as a fallback.
      patches.append({
        'month': int(m.group(1)),
        'day': int(m.group(2)),
        'year': int(m.group(3)),
        'args': args,
        'extra': m.group(5),
      })

    m = match(r"^'''{{[Ii]tem schema\|(\d+)\|(\d+)\|(\d+)(.*?)$", line)
    if m:
      # Note that some pages manually add "#2" after the patch names, so keep any trailing text as a fallback.
      patches.append({
        'month': int(m.group(1)),
        'day': int(m.group(2)),
        'year': int(m.group(3)),
        'args': {'schema': True},
        'extra': m.group(4),
      })

    # Assuming mismatched is doing its job, there should be an even count of {} within the page.
    # That means we can exit the loop once depth reaches 0 (and we exit the Update history section).
    depth += line.count('{') - line.count('}')
    if depth == 0:
      break

  if len(patches) > 0:
    patches_per_page[page.lang][page] = patches

def to_string(patch):
  str = f'{patch["year"]}-{patch["month"]:02}-{patch["day"]:02}'
  if 'args' in patch:
    if 'schema' in patch['args']:
      str += f' (schema)'
    if 'num' in patch['args']:
      str += f' (#{patch["args"]["num"]})'
  if 'extra' in patch:
    str += patch['extra'].replace("'''", "")
  return str

def main(w):
  patches_per_page = {lang: {} for lang in LANGS}
  with pagescraper_queue(pagescraper, patches_per_page) as pages:
    # For now, only parse through pages which use {{Update history}}.
    # In the future, we could handle all pages which use {{Patch name}}.
    for page in Page(w, 'Template:Update history').get_transclusions(namespaces=['Main']):
      pages.put(page)

  # Determine the dates of the major patches by popular vote
  major_patch_dates = defaultdict(lambda: defaultdict(int))
  for lang in LANGS:
    for patches in patches_per_page[lang].values():
      for patch in patches:
        if name := patch['args'].get('major'):
          date = (patch['year'], patch['month'], patch['day'])
          major_patch_dates[name][date] += 1

  major_patches = {}
  for name, dates in major_patch_dates.items():
    best_date = max(dates.keys(), key = lambda date: dates[date])
    major_patches[name] = {'year': best_date[0], 'month': best_date[1], 'day': best_date[2]}

  # Next, check for errors.
  bad_order = {lang: defaultdict(list) for lang in LANGS}
  duplicates = {lang: defaultdict(list) for lang in LANGS}
  wrong_major = {lang: defaultdict(list) for lang in LANGS}
  for lang in LANGS:
    for page, patches in patches_per_page[lang].items():
      # I only want to report these cases:
      # 1. The patch order is wrong (language independent)
      # 2. The same patch is listed twice (retranslation error)
      # 3. A patch's date doesn't match its major= name
      # I don't care about translations being up to date.

      if patches != sorted(patches, key = lambda patch: str(patch)):
        for i, patch in enumerate(patches[:-1]):
          next_patch = patches[i+1]
          if to_string(patch) > to_string(next_patch):
            if patch['year'] == next_patch['year'] and patch['month'] == next_patch['month'] and patch['day'] == next_patch['day']:
              if patch['args'].get('schema') or next_patch['args'].get('schema'):
                continue # As long as it matches the patch Y/M/D, item schema updates can be ordered however.

            bad_order[lang][page].append((to_string(patch), to_string(next_patch)))
            if verbose:
              print(f'Page {page.title} has patches out of order')

      patch_counts = defaultdict(int)
      for patch in patches:
        patch_counts[to_string(patch)] += 1
      for patch, count in patch_counts.items():
        if count > 1:
          duplicates[lang][page].append(patch)
          if verbose:
            print(f'Page {page.title} lists {patch} twice')

      for patch in patches:
        name = patch['args'].get('major')
        if not name:
          continue
        if name not in major_patches:
          print(page, name)
        actual_date = major_patches[name]
        if (patch | actual_date) != patch:
          if page.url_title == '2Fort':
            print('<136>', patch, actual_date, (patch | actual_date))
            exit()
          wrong_major[lang][page].append((name, to_string(actual_date), to_string(patch)))
          if verbose:
            print(f'Page {page.title} has an incorrectly labeled major update')

  all_report_pages = defaultdict(set)
  for lang in LANGS:
    all_report_pages[lang] |= bad_order[lang].keys()
    all_report_pages[lang] |= duplicates[lang].keys()
    all_report_pages[lang] |= wrong_major[lang].keys()

  output = """\
{{{{DISPLAYTITLE: {count} pages with incorrect patches}}}}
Found '''<onlyinclude>{count}</onlyinclude>''' pages where the patch links do not match english, or are not in chronological order. Data as of {date}.

{{{{TOC limit|2}}}}

""".format(
    count=sum((len(pages) for pages in all_report_pages.values())),
    date=time_and_date())

  for lang in all_report_pages:
    if len(all_report_pages[lang]) == 0:
      continue

    output += '== {{lang name|name|%s}} ==\n' % lang
    for page in sorted(all_report_pages[lang]):
      output += '=== [[%s#{{heading|Update history|lang=%s}}|%s]] ===\n' % (page.title, page.lang, page.title)

      if page in bad_order[lang]:
        for error in bad_order[lang][page]:
          output += f'* Patch {error[0]} is listed before {error[1]}\n'
      if page in duplicates[lang]:
        for error in duplicates[lang][page]:
          output += f'* Patch {error} is listed twice\n'
      if page in wrong_major[lang]:
        for error in wrong_major[lang][page]:
          output += f'* Major update [[{error[0]}]] is actually on {error[1]} not {error[2]}\n'

  return output

if __name__ == '__main__':
  import os
  verbose = True
  w = wiki.Wiki('https://wiki.teamfortress.com/w/api.php', user_agent=os.environ['USER_AGENT'])
  with open('wiki_wrong_date.txt', 'w', encoding='utf-8') as f:
    f.write(main(w))
  print(f'Article written to {f.name}')
