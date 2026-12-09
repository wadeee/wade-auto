import requests
import time

# ================= 配置区域 =================
API_BASE_URL = "https://niuniuapis.top"
# 替换为你的实际 API Key
API_TOKEN = "sk-LL5iriYqDmsB188fase92Udy7BjWuesP859CpcZNvtksstje"

HEADERS = {
    "Authorization": f"Bearer {API_TOKEN}",
    "Content-Type": "application/json"
}


# ============================================

def create_video_task():
    """创建视频生成任务 (使用 seedance2.5-flash-A)"""
    url = f"{API_BASE_URL}/v1/videos"

    payload = {
        "model": "niuniu-seedance-2-0-fast-s",
        "prompt": "电影感城市夜景，人物沿湿润街道向前行走，镜头平稳跟拍",
        "seconds": 8,  # 必填：4-30 的整数
        "resolution": "720p",  # 可选：当前文档仅支持 720p
        "aspect_ratio": "16:9",  # 可选：16:9 / 4:3 / 1:1 / 3:4 / 9:16

        # ========================================================
        # ⚠️ 以下为参考素材写法，如果不需要可以保持注释状态。
        # 使用素材时，prompt 里记得用 @图1、@视频1、@音频1 来引用！
        # ========================================================
        # "references": [
        #     {
        #         "type": "image",
        #         "role": "reference",
        #         "source": "https://cdn.example.com/references/character.png"
        #     },
        #     {
        #         "type": "video",
        #         "role": "reference",
        #         "source": "https://cdn.example.com/references/motion.mp4"
        #     },
        #     {
        #         "type": "audio",
        #         "role": "reference",
        #         "source": "https://cdn.example.com/references/dialogue.mp3"
        #     }
        # ]
    }

    print(f"正在请求模型: {payload['model']} (时长: {payload['seconds']}秒)")

    try:
        response = requests.post(url, headers=HEADERS, json=payload)
        response.raise_for_status()

        result = response.json()
        # 兼容不同的 task_id 字段名
        task_id = result.get("task_id") or result.get("id") or result.get("data", {}).get("task_id")

        if not task_id:
            print(f"❌ 创建失败，未找到 task_id。接口返回: {result}")
            return None

        print(f"✅ 任务创建成功！Task ID: {task_id}")
        return task_id

    except requests.exceptions.RequestException as e:
        print(f"❌ 请求发生错误: {e}")
        if hasattr(e, 'response') and e.response is not None:
            print(f"错误详情: {e.response.text}")
        return None


def poll_task_status(task_id, timeout=900, interval=10):
    """轮询查询任务状态 (视频生成较慢，默认超时设为15分钟)"""
    url = f"{API_BASE_URL}/v1/videos/{task_id}"
    start_time = time.time()

    print(f"开始轮询任务状态...")
    while time.time() - start_time < timeout:
        try:
            response = requests.get(url, headers=HEADERS)
            response.raise_for_status()
            result = response.json()

            status = result.get("status", "").lower()
            # 有些接口状态包在 data 里
            if not status and "data" in result:
                status = result["data"].get("status", "").lower()

            print(f"当前状态: {status}")

            # 成功状态
            if status in ["succeeded", "success", "completed"]:
                # 兼容获取 metadata.url 的方式
                metadata = result.get("metadata", {})
                if not metadata and "data" in result:
                    metadata = result["data"].get("metadata", {})

                video_url = metadata.get("url")

                if video_url:
                    print(f"🎉 视频生成成功！链接: {video_url}")
                    return video_url
                else:
                    print(f"⚠️ 成功但无 metadata.url。返回: {result}")
                    return None

            # 失败状态
            elif status in ["failed", "error"]:
                print(f"❌ 任务失败。详情: {result}")
                return None

            time.sleep(interval)

        except requests.exceptions.RequestException as e:
            print(f"查询出错: {e}，重试中...")
            time.sleep(interval)

    print("❌ 任务超时。")
    return None


def download_video(video_url, save_path="flash_output.mp4"):
    """下载视频"""
    print(f"正在下载视频至 {save_path} ...")
    try:
        with requests.get(video_url, stream=True) as r:
            r.raise_for_status()
            with open(save_path, 'wb') as f:
                for chunk in r.iter_content(chunk_size=8192):
                    f.write(chunk)
        print("✅ 下载完成！")
    except Exception as e:
        print(f"❌ 下载失败: {e}")


def main():
    print("--- 开始视频生成流程 (seedance2.5-flash-A) ---")

    task_id = create_video_task()

    if task_id:
        video_url = poll_task_status(task_id)

        if video_url:
            download_video(video_url)

    print("--- 流程结束 ---")


if __name__ == "__main__":
    main()