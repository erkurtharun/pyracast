"use client";
import { createContext, useContext } from "react";

type Capabilities = {
    manage: boolean;
    propose: boolean;
    keep: boolean;
    download: boolean;
    adminView: boolean;
};

export function memberCapabilities(manage: boolean): Capabilities {
    return {
        manage,
        propose: !manage,
        keep: true,
        download: true,
        adminView: manage,
    };
}

export const visitCapabilities: Capabilities = {
    manage: false,
    propose: false,
    keep: false,
    download: false,
    adminView: true,
};

export const WorkspaceCapabilities = createContext(memberCapabilities(false));
export function useWorkspaceCapabilities() {
    return useContext(WorkspaceCapabilities);
}

export function useCanManageWorkspace() {
    return useWorkspaceCapabilities().manage;
}
