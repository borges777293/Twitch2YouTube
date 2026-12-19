            "Vídeo transferido desde Twitch.\n\n"
            f"VOD original: {VIDEO_URL}\n"
            f"Intervalo: {format_timestamp(part_start)} - {format_timestamp(part_end)}\n"
            "Subido automáticamente como vídeo privado."
        )
        report_progress("upload",0,"Preparando subida a YouTube.",
                        completed+1,total_final,True)
        video_id = upload_to_youtube(video_file,upload_title,description,
                                     completed+1,total_final)
        videos.append({
            "title":upload_title,
            "youtube_url":f"https://www.youtube.com/watch?v={video_id}",
            "video_id":video_id,
            "size_bytes":actual_size,
            "start_seconds":int(part_start),
            "end_seconds":int(part_end)
        })
        completed += 1
        shutil.rmtree(part_dir,ignore_errors=True)
        logging.info("Parte subida y eliminada. %s/%s",completed,completed+len(queue))
    callback("finished",title=title,quality=QUALITY,mode=MODE,videos=videos,
             youtube_url=videos[0]["youtube_url"] if len(videos)==1 else "")
    logging.info("Transferencia completada: %s partes",len(videos))

def main():
    try:
        validate_environment()
        if ACTION == "estimate":
            run_estimate()
        else:
            run_transfer()
    except Exception as exc:
        logging.exception("La operación ha fallado.")
        callback("error",message=str(exc)[:1500])
        sys.exit(1)

if __name__ == "__main__":
    main()
