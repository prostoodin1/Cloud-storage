package com.cloudstorage.mobile.documents;

import android.app.job.JobParameters;
import android.app.job.JobService;

public class CloudUploadJob extends JobService {
    private final java.util.Map<JobParameters, java.util.concurrent.atomic.AtomicBoolean> stops = new java.util.concurrent.ConcurrentHashMap<>();
    public boolean onStartJob(JobParameters parameters) {
        java.util.concurrent.atomic.AtomicBoolean stopped = new java.util.concurrent.atomic.AtomicBoolean();
        stops.put(parameters, stopped);
        Thread worker = new Thread(() -> {
            boolean retry = CloudWriteQueue.flush(this, stopped::get);
            if (!stopped.get()) jobFinished(parameters, retry);
            stops.remove(parameters);
        }, "cloud-document-upload");
        worker.start();
        return true;
    }
    public boolean onStopJob(JobParameters parameters) {
        java.util.concurrent.atomic.AtomicBoolean stopped = stops.get(parameters);
        if (stopped != null) stopped.set(true);
        return true;
    }
}
