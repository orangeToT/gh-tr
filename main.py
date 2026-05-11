import requests
from bs4 import BeautifulSoup
import os
import json

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL")

def get_github_trending():
    url = "https://github.com/trending"
    response = requests.get(url)
    soup = BeautifulSoup(response.text, 'html.parser')
    
    repos = []
    articles = soup.select('article.Box-row')[:10]
    
    for article in articles:
        h2 = article.select_one('h2 a')
        repo_name = h2.text.strip().replace('\n', '').replace(' ', '')
        repo_url = "https://github.com" + h2['href']
        
        p = article.select_one('p')
        description = p.text.strip() if p else "説明がありません"
        
        repos.append({
            "name": repo_name,
            "url": repo_url,
            "description": description
        })
        
    return repos

def send_to_discord(repos):
    if not WEBHOOK_URL:
        print("Webhook URLが設定されていません。")
        return

    content = "🔥 **今日のGitHub Trending (Top 5)** 🔥\n\n"
    for repo in repos:
        content += f"**[{repo['name']}]({repo['url']})**\n{repo['description']}\n\n"

    payload = {
        "content": content,
        "username": "GitHub Trending Bot"
    }

    headers = {'Content-Type': 'application/json'}
    response = requests.post(WEBHOOK_URL, data=json.dumps(payload), headers=headers)
    
    if response.status_code == 204:
        print("Discordへの送信が成功しました。")
    else:
        print(f"送信に失敗しました: {response.status_code}")

if __name__ == "__main__":
    trending_repos = get_github_trending()
    send_to_discord(trending_repos)
