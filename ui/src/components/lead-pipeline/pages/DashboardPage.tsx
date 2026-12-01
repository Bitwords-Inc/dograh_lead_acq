"use client";

import '@/components/lead-pipeline/dashboard/lead-pipeline-dashboard.css';

import { useSearchParams } from 'next/navigation';
import { Suspense, useEffect, useState } from 'react';

import { LeadPipelineDashboard } from '@/components/lead-pipeline/dashboard/App';
import { setDashboardTokenGetter } from '@/components/lead-pipeline/dashboard/lib/api';
import { useAuth } from '@/lib/auth';

/** Lead Pipeline: dograh_caller's dashboard, running inside Dograh. */
function LeadPipelineContent() {
    const { user, getAccessToken, redirectToLogin, loading } = useAuth();
    const searchParams = useSearchParams();
    const [ready, setReady] = useState(false);

    useEffect(() => {
        if (!loading && !user) redirectToLogin();
    }, [loading, user, redirectToLogin]);

    useEffect(() => {
        if (loading || !user) return;
        setDashboardTokenGetter(getAccessToken);
        setReady(true);
        return () => setDashboardTokenGetter(null);
    }, [loading, user, getAccessToken]);

    if (!ready) return <div className="lp-dash" style={{ minHeight: '100dvh' }} />;
    return (
        <div className="lp-dash">
            <LeadPipelineDashboard initialBatchId={searchParams.get('batch')} />
        </div>
    );
}

export default function LeadPipelinePage() {
    return (
        <Suspense fallback={null}>
            <LeadPipelineContent />
        </Suspense>
    );
}
